"""Sirenia analysis-comment v1 / dataflow-graph v6 reference translation.

Keep the graph and spectrogram samples intact; only translate audited recording
addresses. Unknown function parameters or binding schemas fail closed.
"""

import copy
import json
import os
from pathlib import Path, PureWindowsPath
import uuid

PREFIX = 'ANALYSIS_JSON:'
FUNCTION_PARAMS = {
    'func.spectrogram': {'wavelet', 'waveletParam', 'f0', 'f1', 'nFreqs', 'logSpacing', 'windowSec', 'hopSec'},
    'func.window': {'windowSec', 'hopSec', 'keepPartialLast'},
    'func.line_length': {'normalizePerSecond'},
    'func.channel_type': {'channelType'},
}
LEGACY_SPECTROGRAM_FIELDS = set('''kind layout packed_indexing nFreqs nTime
    frame_rate_hz storage_rate_hz hop_samples hop_sec_req f0_req f1_used logSpacing
    wavelet wavelet_params value_minmax_valid value_min value_max'''.split())


class RecipeError(ValueError):
    pass


def loads(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        # Older Sirenia database writers escaped JSON quotes for SQL storage.
        if isinstance(text, str):
            normalized = text.replace("''", '"') if "''" in text else text.replace("'", '"') if '"' not in text else text
            try:
                return json.loads(normalized)
            except ValueError:
                pass
        raise RecipeError('Invalid analysis JSON') from None


def dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def formation(comments):
    """Return recipe plus wrapper; no recipe is distinct from an invalid one."""
    comments = (comments or '').strip()
    if comments.startswith(PREFIX):
        return comments, None, []
    if not comments.startswith('{'):
        return None, None, []
    wrapper = loads(comments)
    if not isinstance(wrapper, dict):
        raise RecipeError('Analysis comments must be an object')
    keys = [key for key in ('formationJson', 'analysisGraphJson') if wrapper.get(key)]
    if not keys:
        return None, wrapper, []
    values = [wrapper[key].strip() if isinstance(wrapper[key], str) else '' for key in keys]
    if len(set(values)) != 1 or not values[0].startswith(PREFIX):
        raise RecipeError('Ambiguous or unsupported analysis recipe')
    return values[0], wrapper, keys


def legacy_spectrogram(comments):
    recipe, meta, _ = formation(comments)
    return (not recipe and isinstance(meta, dict) and meta.get('kind') == 'cwt_spectrogram'
            and meta.get('layout') == 'packed_frames'
            and type(meta.get('nFreqs')) is int and meta['nFreqs'] > 0
            and not (set(meta) - LEGACY_SPECTROGRAM_FIELDS))


def path_key(value):
    value = str(value)
    if PureWindowsPath(value).is_absolute():
        return str(PureWindowsPath(value)).replace('\\', '/').casefold()
    return os.path.normcase(str(Path(value).resolve())).replace('\\', '/')


def stable_id(file_name, handle, identity):
    return str(uuid.uuid5(uuid.UUID(int=0), f'offline-pvfs|{file_name}|{handle}|{identity}'))


def durable_key(file_name, handle, identity):
    return f'pvfs|{file_name}|{handle}|{identity}'


class RecipeRemapper:
    def __init__(self, rows, source, source_uuid, destination, destination_uuid):
        self.rows = {row['id']: dict(row) for row in rows}
        self.source = Path(source).resolve() if source is not None else None
        self.source_uuid = source_uuid
        self.destination = Path(destination).resolve() if destination is not None else None
        self.destination_uuid = destination_uuid

    def recipe(self, comments, mapping=None, depth=0):
        if self.source is None or self.destination is None or self.destination_uuid is None:
            raise RecipeError('Recording identity is required to remap analysis recipes')
        text, wrapper, keys = formation(comments)
        if text is None:
            raise RecipeError('Derived channel has no source recipe')
        root = loads(text[len(PREFIX):])
        if (not isinstance(root, dict) or root.get('schema') != 'analysis_comment'
                or type(root.get('v')) is not int or root['v'] != 1):
            raise RecipeError('Unsupported analysis recipe version')
        graph, dependencies = self.graph(root.get('subgraph'), mapping, depth=depth)
        if mapping is None:
            return comments, dependencies
        root['subgraph'] = graph
        rewritten = PREFIX + dumps(root)
        if wrapper is None:
            return rewritten, dependencies
        for key in keys:
            wrapper[key] = rewritten
        return dumps(wrapper), dependencies

    def _parameters(self, node):
        if 'params' not in node:
            return
        params = node['params']
        known = FUNCTION_PARAMS.get(node.get('functionId'))
        if (not isinstance(params, dict) or known is None or set(params) - known
                or any(isinstance(value, (dict, list)) for value in params.values())):
            raise RecipeError(f"Unsupported analysis parameters: {node.get('functionId')}")

    def graph(self, document, mapping=None, *, workspace=False, depth=0):
        if (depth > 24 or not isinstance(document, dict) or document.get('schema') != 'dataflow_graph'
                or type(document.get('version')) is not int or document['version'] != 6
                or not isinstance(document.get('nodes'), list) or not isinstance(document.get('edges'), list)):
            raise RecipeError('Unsupported or excessively nested analysis graph')
        graph = copy.deepcopy(document)
        nodes, edges = graph['nodes'], graph['edges']
        plan = graph.get('plan', [])
        if not isinstance(plan, list):
            raise RecipeError('Invalid analysis execution plan')
        for step in plan:
            if not isinstance(step, dict):
                raise RecipeError('Invalid analysis execution step')
            self._parameters(step)
        keys, gone, dependencies = set(), set(), set()
        has_input = False
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get('graphNodeId'), str) or not node['graphNodeId'] or node['graphNodeId'] in keys:
                raise RecipeError('Ambiguous graph node identity')
            key = node['graphNodeId']
            keys.add(key)
            self._parameters(node)
            if node.get('kind') == 'Source':
                has_input = True
                descriptor, local = self.descriptor(node.get('input'), mapping, depth)
                dependencies.update(local)
                node['input'] = descriptor
                if mapping is not None and any(mapping[channel] is None for channel in local):
                    gone.add(key)
            elif node.get('kind') in ('Processor', 'Output'):
                descriptor = node.get('input', {})
                binding = descriptor.get('binding', {}) if isinstance(descriptor, dict) else None
                metadata = descriptor.get('metadata', {}) if isinstance(descriptor, dict) else None
                if (not isinstance(binding, dict) or not isinstance(metadata, dict)
                        or binding.get('type') not in (None, 'Function', 'Unbound') or metadata.get('formationJson')):
                    raise RecipeError('Recorded binding on a non-source graph node')
            else:
                raise RecipeError('Unknown analysis graph node kind')
            if 'materialized' in node:
                materialized = node['materialized']
                handle = materialized.get('pvfsChannelIndex') if isinstance(materialized, dict) else None
                if type(handle) is not int or handle - 1 not in self.rows:
                    raise RecipeError('Unresolved materialized graph channel')
                if mapping is not None:
                    if mapping[handle - 1] is None:
                        node.pop('materialized')
                        if workspace:
                            gone.add(key)
                    else:
                        materialized['pvfsChannelIndex'] = mapping[handle - 1] + 1
        for edge in edges:
            if (not isinstance(edge, dict) or edge.get('src') not in keys or edge.get('dst') not in keys
                    or edge.get('inputParams')):
                raise RecipeError('Dangling edge or unsupported graph edge parameters')
        if not workspace and not has_input:
            raise RecipeError('Derived recipe has no identifiable input')
        if mapping is not None and workspace:
            while True:
                children = {edge['dst'] for edge in edges if edge['src'] in gone}
                if children <= gone:
                    break
                gone.update(children)
            graph['nodes'] = [node for node in nodes if node['graphNodeId'] not in gone]
            graph['edges'] = [edge for edge in edges if edge['src'] not in gone and edge['dst'] not in gone]
            if 'plan' in graph:
                graph['plan'] = [step for step in plan if step.get('nodeId') not in gone]
        return graph, dependencies

    def _scope(self, path, identity):
        if identity:
            try:
                parsed = uuid.UUID(identity)
            except (ValueError, TypeError, AttributeError):
                raise RecipeError('Invalid recorded source UUID') from None
            if not parsed.int:
                raise RecipeError('Invalid recorded source UUID')
            return parsed == self.source_uuid
        return bool(path) and path_key(path) == path_key(self.source)

    def descriptor(self, original, mapping, depth):
        if self.source is None or self.destination is None or self.destination_uuid is None:
            raise RecipeError('Recording identity is required to remap analysis sources')
        if not isinstance(original, dict):
            raise RecipeError('Invalid source descriptor')
        item = copy.deepcopy(original)
        binding, meta = item.get('binding'), item.get('metadata', {})
        if not isinstance(binding, dict) or not isinstance(meta, dict):
            raise RecipeError('Invalid source binding/metadata')
        kind = binding.get('type')
        if kind == 'Stream':
            # Live stream UUIDs are hardware identity, not recorded channel IDs.
            local = set()
            if 'removalChannelId' in meta:
                channel = meta['removalChannelId']
                if not self._scope(meta.get('removalRecording'), meta.get('removalFileUuid')):
                    raise RecipeError('Ambiguous live-source removal identity')
                self._removal(meta, channel, mapping)
                local.add(channel)
            self._nested(meta, local, mapping, depth)
            item['metadata'] = meta
            return item, local
        if kind not in ('PvfsChannel', 'Raster', 'Fscv'):
            raise RecipeError(f'Unsupported source binding: {kind}')
        field = 'channelIndex' if kind == 'PvfsChannel' else 'pvfsChannelIndex'
        handle = binding.get(field)
        channel = binding.get('databaseChannelId', handle - 1 if type(handle) is int else -1)
        if channel == -1 and type(channel) is int and type(handle) is int:
            channel = handle - 1
        if type(handle) is not int or type(channel) is not int or channel < 0 or handle != channel + 1:
            raise RecipeError('Inconsistent recorded channel ID/handle')
        ref = meta.get('pvfsRecordedSource', {})
        if not isinstance(ref, dict) or (ref and (type(ref.get('id')) is not int or ref['id'] != channel)):
            raise RecipeError('Invalid recorded source reference')
        scope = ref.get('recording', '') if ref else meta.get('recordingPath', '')
        identity = ref.get('recordingUuid', '') if ref else meta.get('recordingUuid', '')
        if not ref and not scope and not identity:
            scope, identity = meta.get('removalRecording', ''), meta.get('removalFileUuid', '')
        stored = binding.get('fileName', '')
        if not isinstance(stored, str) or not stored:
            raise RecipeError('Missing source recording filename')
        legacy = not scope and not identity
        if legacy:
            if ref or not (Path(stored).is_absolute() or PureWindowsPath(stored).is_absolute()) or path_key(stored) != path_key(self.source):
                raise RecipeError('Legacy graph input lacks a matching absolute recording path')
            if 'fileName' in meta and path_key(meta['fileName']) != path_key(stored):
                raise RecipeError('Conflicting legacy recording paths')
        elif not self._scope(scope, identity):
            if ref:
                return item, set()  # Explicit external scope: preserve the whole descriptor.
            raise RecipeError('Ambiguous external graph input')
        row = self.rows.get(channel)
        if row is None:
            raise RecipeError('Recorded input refers to an unknown local channel')
        recipe, wrapper, _ = formation(row.get('comments'))
        analysis = bool(recipe) or (row.get('device_name') or '').strip() == 'AnalysisChannel' or bool((wrapper or {}).get('originFunctionNodeId'))
        identity_name = ((wrapper or {}).get('analysisIdentityName') or row['filename'].strip()) if analysis else row['name']
        if legacy:
            if (item.get('durableKey') != durable_key(stored, handle, identity_name)
                    or item.get('descriptorId', '').strip('{}').lower() != stable_id(stored, handle, identity_name)):
                raise RecipeError('Stale legacy source descriptor identity')
        if 'fileChannelIndex' in meta and (type(meta['fileChannelIndex']) is not int or meta['fileChannelIndex'] != handle):
            raise RecipeError('Conflicting source channel handle')
        local = {channel}
        self._nested(meta, local, mapping, depth)
        if 'removalChannelId' in meta:
            self._removal(meta, channel, mapping)
        if mapping is None or mapping[channel] is None:
            return item, local
        new = mapping[channel]
        label = self.destination.as_posix() if (Path(stored).is_absolute() or PureWindowsPath(stored).is_absolute()) else self.destination.name
        binding.update(databaseChannelId=new, fileName=label)
        binding[field] = new + 1
        meta.update(fileName=label, fileChannelIndex=new + 1, recordingPath=path_key(self.destination), recordingUuid=str(self.destination_uuid))
        if ref:
            ref.update(id=new, recording=path_key(self.destination), recordingUuid=str(self.destination_uuid))
        descriptor_id = stable_id(label, new + 1, identity_name)
        item.update(durableKey=durable_key(label, new + 1, identity_name), descriptorId=descriptor_id)
        if kind in ('Raster', 'Fscv'):
            binding['rasterId' if kind == 'Raster' else 'fscvId'] = descriptor_id
        item.update(binding=binding, metadata=meta)
        return item, local

    def _nested(self, meta, local, mapping, depth):
        if meta.get('formationJson'):
            rewritten, nested = self.recipe(meta['formationJson'], mapping, depth + 1)
            local.update(nested)
            if mapping is not None:
                meta['formationJson'] = rewritten

    def _removal(self, meta, channel, mapping):
        if (type(channel) is not int or channel not in self.rows or meta.get('removalChannelId') != channel
                or meta.get('removalStorage') != self.rows[channel]['filename']):
            raise RecipeError('Stale graph removal binding')
        if mapping is not None and mapping[channel] is not None:
            meta.update(removalChannelId=mapping[channel], removalRecording=path_key(self.destination), removalFileUuid=str(self.destination_uuid))

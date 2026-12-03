"""Remove soft-deleted recording channels by writing a verified compact PVFS."""

import argparse
from pathlib import Path
import sys

from pvfs_tools.Core.compact import compact_recording


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Physically remove soft-deleted channels from an offline PVFS recording.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  python -m pvfs_tools.examples.pvfs_compact_cli -i recording.pvfs -o compact.pvfs
  python -m pvfs_tools.examples.pvfs_compact_cli -i recording.pvfs

Without --output (or with the input path as output), the verified compact file
replaces the input. Use --output to retain the original. A distinct output must
not already exist. Close the recording in Sirenia and other applications first.

Legacy recordings without is_deleted warn and do nothing. Recordings with no
deleted channels also remain untouched; no output is created in either case.
The result has a new file UUID and dense channel IDs, with indexed channels
before video. Deleted channels' payloads, annotations and channel parameters
are removed. Local power/coherence outputs that depend on removed channels
are also removed, including downstream outputs. Overwritten spectrograms retain
their active replacement and packed data. Supported analysis source recipes
and power references are remapped; explicit external references are preserved.
Surviving payload bytes are retained without re-encoding.

Supports self-contained indexed/video recordings, power references and audited
basic metadata, including Sirenia's standard power_reference_delete trigger.
Analysis-comment v1 / graph v6 recipes support spectrogram, window, line-length
and channel-type operations, including nested recorded inputs. Supported saved
canvases retain their latest revision with deleted branches removed. Legacy
packed CWT display metadata is preserved. Unknown recipe versions, parameters
or ambiguous source identities are refused.
Segmented/external recordings, other complex analysis dependencies, custom database
views/triggers and unclassified metadata/storage are refused without replacing
the input. Use Sirenia's compact-copy tool for those recording formats.

Exit status: 0 = completed or safely skipped; 1 = failed; 2 = invalid arguments.
""",
    )
    parser.add_argument('-i', '--input', required=True, type=Path, metavar='PVFS', help='Input PVFS recording (required).')
    parser.add_argument('-o', '--output', type=Path, metavar='PVFS', help='New output path; omit to replace the input after verification.')
    args = parser.parse_args(argv)
    try:
        result = compact_recording(args.input, args.output)
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if result.skipped:
        print(f"WARNING: {result.skipped}", file=sys.stderr)
    else:
        print(f"Removed {result.removed_channels} channels / {result.removed_members} payload members.")
        print(f"Size: {result.original_bytes:,} -> {result.compacted_bytes:,} bytes")
        print(f"Output: {result.output}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

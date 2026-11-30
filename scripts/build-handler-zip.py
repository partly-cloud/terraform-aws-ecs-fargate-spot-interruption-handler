#!/usr/bin/env python3
"""Build dist/handler.zip from src/index.py.

The zip is committed, so it is present wherever the module is installed. A zip built by the archive
provider at plan time is missing when a saved plan is applied in another job or on another machine.

The zip is byte-reproducible: stored without compression, with a fixed timestamp and file mode, so CI can
rebuild it and fail when the committed zip does not match the source.
"""
import os
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = os.path.join(ROOT, 'src', 'index.py')
OUTPUT = os.path.join(ROOT, 'dist', 'handler.zip')


def main():
    with open(SOURCE, 'rb') as source:
        content = source.read()
    info = zipfile.ZipInfo('index.py', date_time=(1980, 1, 1, 0, 0, 0))
    info.external_attr = 0o100644 << 16  # regular file, rw-r--r--
    info.create_system = 3  # Unix, so the file mode is kept
    info.compress_type = zipfile.ZIP_STORED
    os.makedirs(os.path.dirname(OUTPUT), exist_ok=True)
    with zipfile.ZipFile(OUTPUT, 'w') as archive:
        archive.writestr(info, content)
    print(f"Wrote {os.path.relpath(OUTPUT, ROOT)}")


if __name__ == '__main__':
    main()

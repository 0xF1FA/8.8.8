#!/usr/bin/env python3
"""Package named repository files for an atomic GitHub Git-data commit.

This performs no network operations. Text entries can go directly into a
create_tree call. PNG entries require create_blob(encoding='base64') first.
"""
import argparse
import base64
import json
from pathlib import Path

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--root', default='.')
p.add_argument('paths', nargs='+')
a = p.parse_args()
root = Path(a.root).resolve()
result = []
for name in a.paths:
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        p.error('Every path must be an existing file inside the repository')
    relative = path.relative_to(root).as_posix()
    if any(x.lower() == '.llm' or x.lower().endswith('.llm') for x in path.parts):
        p.error('Untrusted path refused')
    raw = path.read_bytes()
    if path.suffix.lower() == '.png':
        result.append({'path': relative, 'mode': '100644', 'type': 'blob',
                       'encoding': 'base64', 'content': base64.b64encode(raw).decode('ascii')})
    else:
        result.append({'path': relative, 'mode': '100644', 'type': 'blob',
                       'encoding': 'utf-8', 'content': raw.decode('utf-8')})
print(json.dumps(result, separators=(',', ':')))

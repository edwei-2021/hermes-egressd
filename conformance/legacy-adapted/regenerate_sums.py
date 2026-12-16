import hashlib, os
os.chdir(os.path.dirname(os.path.abspath(__file__)))
# 對 adapted 目錄重新生成 SHA256SUMS（排除 SHA256SUMS 本身與本腳本）
lines = []
for root, _, files in os.walk('.'):
    for name in files:
        if name == 'SHA256SUMS':
            continue
        p = os.path.relpath(os.path.join(root, name), '.')
        if '__pycache__' in p or p.endswith('.pyc'):
            continue
        h = hashlib.sha256(open(p, 'rb').read()).hexdigest()
        lines.append(f"{h}  {p}")
open('SHA256SUMS', 'w').write('\n'.join(sorted(lines)) + '\n')
print('rebuilt SHA256SUMS for', len(lines), 'files')
# 驗證能通過自身完整性檢查
bad = 0
for line in open('SHA256SUMS'):
    h, name = line.split(maxsplit=1)
    if hashlib.sha256(open(name.strip(), 'rb').read()).hexdigest() != h:
        print('BAD', name); bad += 1
print('self-verify mismatch =', bad)

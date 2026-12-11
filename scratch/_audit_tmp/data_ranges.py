import csv, glob, os, sys
for d in ["scratch_data","scratch_data_2y"]:
    print("==",d)
    for f in sorted(glob.glob(d+"/*.csv")):
        with open(f) as fh:
            rows=fh.read().splitlines()
        hdr=rows[0]; first=rows[1].split(",")[0]; last=rows[-1].split(",")[0]
        days=len(set(r[:10] for r in rows[1:]))
        print(f"{os.path.basename(f):16s} n={len(rows)-1:6d} days={days:4d} {first} -> {last}  hdr={hdr if f.endswith('NSEI.csv') else ''}")

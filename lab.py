import gzip, json, pickle
from pathlib import Path
from exposure import sources as S
import traceback
arch = S.nbm_archive(120); print("runs", len(arch))
tow = None
for d in (120, 90, 60):
    try:
        tow = S.towers(d, Path(f"tw{d}.csv.gz")); print("towers", d, len(tow)); break
    except Exception: traceback.print_exc()
pickle.dump((arch, tow), gzip.open("lab.pkl.gz", "wb"))

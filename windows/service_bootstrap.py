"""Trusted protected release root, launched with -I -B by the SCM host."""
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
if __name__=='__main__':
    if sys.argv[1:2] == ['--approve-restore']:
        from iberbag.windows_restore import main
    elif sys.argv[1:2] == ['--check-restore-proof']:
        from iberbag.windows_restore import check_proof_file as main
    elif sys.argv[1:2] == ['--check-crl']:
        from iberbag.windows_crl import main
    else:
        from iberbag.windows_service import main
    raise SystemExit(main())

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent / "src"))
from kks_missing_mod_resolver.gui import main

raise SystemExit(main())

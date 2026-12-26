# Register the repository root as the tomato package for local pytest.
import importlib.util,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('tomato',Path(__file__).with_name('__init__.py'))
sys.modules['tomato']=importlib.util.module_from_spec(spec)

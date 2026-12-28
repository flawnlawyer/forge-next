"""Run a script that starts a sandbox worker itself in a logon session of its own: in_session.py <script.py> <args...>"""
import pathlib, sys; sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "src"))
from forge.sandbox._session import run_in_new_session
sys.exit(run_in_new_session([sys.executable] + sys.argv[1:]))

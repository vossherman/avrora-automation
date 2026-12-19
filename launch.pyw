"""Double-click entry point; prefer this project's Windows environment."""
from pathlib import Path
import subprocess
import sys


def main():
    project = Path(__file__).resolve().parent
    environment = project / ".venv"
    executable = environment / "Scripts" / "pythonw.exe"
    if sys.platform == "win32" and executable.exists() and Path(sys.prefix).resolve() != environment.resolve():
        subprocess.Popen([str(executable), str(project / "launch.pyw")], cwd=project,
                         creationflags=subprocess.CREATE_NO_WINDOW)
        return
    sys.path.insert(0, str(project / "src"))
    # pythonw has no stderr. CustomTkinter writes font fallback warnings on import.
    if sys.stderr is None:
        logs = project / "artifacts"
        logs.mkdir(exist_ok=True)
        sys.stderr = (logs / "gui-launch.stderr.log").open("w", encoding="utf-8")
    from avrora_automation.gui import run
    run()


if __name__ == "__main__":
    main()

"""TradingAgents: multi-agent LLM financial trading framework."""

__version__ = "0.7.1"

from dotenv import find_dotenv, load_dotenv

# Load .env at package import so DEFAULT_CONFIG's env-var overlay and every LLM
# client see the user's keys whichever entry point started the process.
# usecwd=True walks from the working directory, so the installed console script
# finds the project's .env rather than looking beside site-packages. Values the
# caller has already exported are never overridden.
load_dotenv(find_dotenv(usecwd=True))
load_dotenv(find_dotenv(".env.enterprise", usecwd=True), override=False)


def _ensure_windows_user_key(name: str) -> None:
    """Fill a missing provider key from the Windows user environment.

    Some launchers (service managers, scheduled tasks) predate the user-level
    variable and do not inherit it. The key still lives only in the system
    environment; this only brings it into this process when absent.
    """
    import os
    import sys

    if os.environ.get(name) or sys.platform != "win32":
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, name)
        if value:
            os.environ[name] = str(value)
    except OSError:
        pass


_ensure_windows_user_key("MINIMAX_CN_API_KEY")

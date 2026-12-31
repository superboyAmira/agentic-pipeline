"""Git variants for temporary test repositories."""
import subprocess


class Sha256GitMixin:
    def git(self, *args, cwd=None):
        if args[0] != "init":
            return super().git(*args, cwd=cwd)
        try:
            return super().git(*args, "--object-format=sha256", cwd=cwd)
        except subprocess.CalledProcessError as exc:
            message = (exc.stderr or "").partition("\n")[0]
            if (("unknown option" in message and "object-format" in message)
                    or ("unsupported object format" in message and "sha256" in message)
                    or "unknown hash algorithm 'sha256'" in message):
                self.skipTest("Git SHA-256 unavailable")
            raise

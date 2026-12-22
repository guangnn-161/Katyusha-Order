"""Compare the release OpenAPI TypeScript output without loading a user's profile."""
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sys

from .auth030_offline import isolated_profile


def main(output: Path):
    root = Path(__file__).resolve().parents[2]
    generator = root / "tools" / "generate_api_types.py"
    checked_in = root / "frontend" / "src" / "lib" / "api.generated.ts"
    generated = (output / "api.generated.ts").resolve()
    sys.argv = [str(generator), "--output", str(generated)]
    with isolated_profile(output / "contract-backend") as guard:
        runpy.run_path(str(generator), run_name="__main__")
    expected = checked_in.read_text(encoding="utf-8")
    observed = generated.read_text(encoding="utf-8")
    report = {
        "byte_order_matches": observed == expected, "network_attempts": len(guard.attempts),
        "expected_sha256": sha256(expected.encode()).hexdigest(),
        "generated_sha256": sha256(observed.encode()).hexdigest(),
    }
    (output / "contract.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    if guard.attempts:
        raise RuntimeError("OpenAPI type check failed, see contract.json.")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())

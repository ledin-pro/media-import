#!/usr/bin/env bash
# Synthetic self-tests for stage-tesseract.ps1. No network, no host tooling
# beyond bash, python3, tar (with zstd support) and pwsh.
#
#   ./selftest.sh
#
# Builds throwaway archives in a temp dir, points a generated manifest at a
# file:// mirror, and asserts the helper stages, verifies, and rejects bad input.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/tess-stage-selftest.XXXXXX")
trap 'rm -rf "$work"' EXIT

PWSH=${PWSH:-pwsh}
command -v "$PWSH" >/dev/null || { echo "pwsh not found; set PWSH=/path/to/pwsh" >&2; exit 2; }

pass=0
fail=0
check() { if eval "$2"; then echo "ok   $1"; pass=$((pass+1)); else echo "FAIL $1"; fail=$((fail+1)); fi; }

mkdir -p "$work/src/pk/ucrt64/bin" "$work/src/pk/ucrt64/share/tessdata" "$work/mirror"
printf 'exe\n' > "$work/src/pk/ucrt64/bin/tesseract.exe"
printf 'dll\n' > "$work/src/pk/ucrt64/bin/libdep.dll"
printf 'eng\n' > "$work/src/pk/ucrt64/share/tessdata/eng.traineddata"
(cd "$work/src/pk" && tar --zstd -cf "$work/mirror/pk.tar.zst" ucrt64)

python3 - "$work" <<'PY'
import hashlib, json, os, sys, tarfile
work = sys.argv[1]
arc = os.path.join(work, "mirror", "pk.tar.zst")
tar = tarfile.open(arc)
pairs = [("ucrt64/bin/tesseract.exe", "bin/tesseract.exe"),
         ("ucrt64/bin/libdep.dll", "bin/libdep.dll"),
         ("ucrt64/share/tessdata/eng.traineddata", "share/tessdata/eng.traineddata")]
staged = [{"member": m, "dest": d, "bytes": tar.getmember(m).size,
           "sha256": hashlib.sha256(tar.extractfile(m).read()).hexdigest()} for m, d in pairs]
base = {"schema": "media-import/windows-tesseract-staging-manifest/v1",
        "source": {"repo": "file://" + os.path.join(work, "mirror") + "/"},
        "pins": {"engine": "5.5.5-1", "langs": "4.1.0-3"}}
pkg = {"name": "pk", "version": "1-1", "filename": "pk.tar.zst",
       "sha256": hashlib.sha256(open(arc, "rb").read()).hexdigest(),
       "bytes": os.path.getsize(arc), "root": True, "depends": [], "staged": staged}
json.dump(dict(base, packages=[pkg]), open(os.path.join(work, "good.json"), "w"))
bad = json.loads(json.dumps(pkg)); bad["staged"][0]["member"] = "../../etc/passwd"
json.dump(dict(base, packages=[bad]), open(os.path.join(work, "traversal.json"), "w"))
PY

run() { "$PWSH" -NoLogo -NoProfile -File "$here/stage-tesseract.ps1" "$@"; }

run -StageDir "$work/stage" -ManifestPath "$work/good.json" -CacheDir "$work/cache" >/dev/null 2>&1 \
  && stage_ok=1 || stage_ok=0
check "stages from a synthetic manifest" '[ "$stage_ok" = 1 ]'
check "stages the engine binary" 'cmp -s "$work/stage/bin/tesseract.exe" "$work/src/pk/ucrt64/bin/tesseract.exe"'
check "stages language data" 'test -f "$work/stage/share/tessdata/eng.traineddata"'
check "writes a staging report" 'test -f "$work/stage/staging-report.json"'

check "VerifyOnly accepts a good stage" 'run -StageDir "$work/stage" -ManifestPath "$work/good.json" -VerifyOnly >/dev/null 2>&1'
printf 'x' > "$work/stage/bin/libdep.dll"
check "VerifyOnly rejects a corrupted file" '! run -StageDir "$work/stage" -ManifestPath "$work/good.json" -VerifyOnly >/dev/null 2>&1'

cp "$work/mirror/pk.tar.zst" "$work/pk.keep"
printf 'x' >> "$work/mirror/pk.tar.zst"
check "rejects a download whose hash changed" '! run -StageDir "$work/stage2" -ManifestPath "$work/good.json" -CacheDir "$work/cache2" >/dev/null 2>&1'
mv "$work/pk.keep" "$work/mirror/pk.tar.zst"

check "rejects a path traversal member" '! run -StageDir "$work/stage3" -ManifestPath "$work/traversal.json" -CacheDir "$work/cache3" >/dev/null 2>&1'

# A package whose "DLL" is really a symlink must be refused after extraction.
mkdir -p "$work/evil/src/ucrt64/bin"
printf 'x\n' > "$work/evil/src/ucrt64/bin/tesseract.exe"
ln -s /etc/passwd "$work/evil/src/ucrt64/bin/libdep.dll"
(cd "$work/evil/src" && tar --zstd -cf "$work/mirror/evil.tar.zst" ucrt64)
python3 - "$work" <<'PY'
import hashlib, json, os, sys, tarfile
work = sys.argv[1]
arc = os.path.join(work, "mirror", "evil.tar.zst")
tar = tarfile.open(arc)
staged = []
for member in ("ucrt64/bin/tesseract.exe", "ucrt64/bin/libdep.dll"):
    m = tar.getmember(member)
    data = tar.extractfile(m).read() if m.isfile() else b"link"
    staged.append({"member": member, "dest": "bin/" + member.rsplit("/", 1)[-1],
                   "bytes": m.size, "sha256": hashlib.sha256(data).hexdigest()})
manifest = {"schema": "media-import/windows-tesseract-staging-manifest/v1",
            "source": {"repo": "file://" + os.path.join(work, "mirror") + "/"},
            "pins": {"engine": "x", "langs": "y"},
            "packages": [{"name": "evil", "version": "1", "filename": "evil.tar.zst",
                          "sha256": hashlib.sha256(open(arc, "rb").read()).hexdigest(),
                          "bytes": os.path.getsize(arc), "root": True,
                          "depends": [], "staged": staged}]}
json.dump(manifest, open(os.path.join(work, "symlink.json"), "w"))
PY
check "rejects a symlink member" '! run -StageDir "$work/stage5" -ManifestPath "$work/symlink.json" -CacheDir "$work/cache5" >/dev/null 2>&1'

check "SkipDownload fails on a cold cache" '! run -StageDir "$work/stage4" -ManifestPath "$work/good.json" -CacheDir "$work/cache4" -SkipDownload >/dev/null 2>&1'

# --- Input containment: hostile package/dest names must be refused -----------
# A manifest package filename that tries to escape the cache/ or stage dirs is a
# hostile input and must be rejected before any download or write.
python3 - "$work" <<'PY'
import json, os, sys
work = sys.argv[1]
base = json.load(open(os.path.join(work, "good.json")))
for label, mutate in {
    "evil-filename": lambda pkg: pkg.update(filename="../escape.tar.zst"),
    "absolute-filename": lambda pkg: pkg.update(filename="/tmp/escape.tar.zst"),
    "evil-dest": lambda pkg: pkg["staged"][0].update(dest="../../escape.bin"),
    "absolute-dest": lambda pkg: pkg["staged"][0].update(dest="/tmp/escape.bin"),
}.items():
    manifest = json.loads(json.dumps(base))
    mutate(manifest["packages"][0])
    json.dump(manifest, open(os.path.join(work, label + ".json"), "w"))
PY
check "rejects a package filename that escapes the cache dir" '! run -StageDir "$work/stage-ef" -ManifestPath "$work/evil-filename.json" -CacheDir "$work/cache-ef" >/dev/null 2>&1'
check "rejects an absolute package filename" '! run -StageDir "$work/stage-af" -ManifestPath "$work/absolute-filename.json" -CacheDir "$work/cache-af" >/dev/null 2>&1'
check "rejects a dest that escapes the stage dir" '! run -StageDir "$work/stage-ed" -ManifestPath "$work/evil-dest.json" -CacheDir "$work/cache-ed" >/dev/null 2>&1'
check "rejects an absolute dest" '! run -StageDir "$work/stage-ad" -ManifestPath "$work/absolute-dest.json" -CacheDir "$work/cache-ad" >/dev/null 2>&1'
check "no absolute escaped dest file was written" '[ ! -e /tmp/escape.bin ]'

# --- Output containment: StageDir/CacheDir must not overlap ------------------
check "rejects a CacheDir nested inside StageDir" '! run -StageDir "$work/stage-ov" -ManifestPath "$work/good.json" -CacheDir "$work/stage-ov/cache" >/dev/null 2>&1'
check "rejects a StageDir nested inside CacheDir" '! run -StageDir "$work/cache-ov/stage" -ManifestPath "$work/good.json" -CacheDir "$work/cache-ov" >/dev/null 2>&1'
check "rejects an identical CacheDir and StageDir" '! run -StageDir "$work/same" -ManifestPath "$work/good.json" -CacheDir "$work/same" >/dev/null 2>&1'

# --- URL provenance: sanitized base URL, HTTPS or local file only ------------
python3 - "$work" <<'PY'
import json, os, sys
work = sys.argv[1]
base = json.load(open(os.path.join(work, "good.json")))
for label, repo in {
    "http-repo": "http://repo.msys2.org/mingw/ucrt64/",
    "insecure-traversal": "https://host/../escape/",
    "file-host": "file://otherhost/tmp/",
}.items():
    manifest = json.loads(json.dumps(base))
    manifest["source"]["repo"] = repo
    json.dump(manifest, open(os.path.join(work, label + ".json"), "w"))
PY
check "rejects a plain-HTTP base URL" '! run -StageDir "$work/stage-http" -ManifestPath "$work/http-repo.json" -CacheDir "$work/cache-http" >/dev/null 2>&1'
check "rejects a base URL with path traversal" '! run -StageDir "$work/stage-tr" -ManifestPath "$work/insecure-traversal.json" -CacheDir "$work/cache-tr" >/dev/null 2>&1'
check "rejects a remote file:// host" '! run -StageDir "$work/stage-fh" -ManifestPath "$work/file-host.json" -CacheDir "$work/cache-fh" >/dev/null 2>&1'
check "accepts a local file:// source" 'run -StageDir "$work/stage-okfile" -ManifestPath "$work/good.json" -CacheDir "$work/cache-okfile" >/dev/null 2>&1'

echo
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]

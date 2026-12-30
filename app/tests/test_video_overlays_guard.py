"""Regression test for video-overlays.js photoOnly() stale timeout guard (NJC BUG B01)."""
import pathlib
import shutil
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent.parent


def test_photo_only_timeout_ignores_stale_generation():
    node = shutil.which("node")
    assert node, "node required to run video-overlays photoOnly guard"
    js_path = str(ROOT / "site" / "js" / "video-overlays.js")
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const m = src.match(/var PROBE_MAX =[\s\S]*?\n  function useResult\(/);
if (!m) { console.error('could not locate photoOnly block'); process.exit(2); }
const block = m[0].replace(/\n  function useResult\($/, '');

const timers = [];
const photoCbs = [];
const ctx = {
  gen: 1,
  api: { photos: null },
  E: {
    thumb: (u) => '/api/thumb?u=' + encodeURIComponent(u),
    photo: (u, cb) => { photoCbs.push({ u, cb }); },
    paced: () => 1000,
  },
  setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
};
vm.runInNewContext(block + '\nthis._photoOnly = photoOnly;', ctx);

let oldDoneCalls = 0;
ctx._photoOnly(['https://encrypted-tbn0.gstatic.com/images?q=tbn:old1'], () => { oldDoneCalls++; });

// Simulate a newer rebuild starting before PROBE_MAX or E.photo settles.
ctx.gen = 2;
const freshPhotos = { kept: ['NEW_THUMB'], dropped: [], settled: true };
ctx.api.photos = freshPhotos;

// Fire the old PROBE_MAX timeout and any in-flight E.photo callback.
for (const t of timers) t.fn();
for (const p of photoCbs) p.cb(true);

if (oldDoneCalls !== 0) {
  console.error('stale photoOnly called done() ' + oldDoneCalls + ' time(s)');
  process.exit(1);
}
if (ctx.api.photos !== freshPhotos) {
  console.error('stale photoOnly overwrote api.photos:', JSON.stringify(ctx.api.photos));
  process.exit(1);
}
"""
    r = subprocess.run([node, "-e", script, js_path], capture_output=True, text=True, timeout=10)
    assert r.returncode == 0, f"photoOnly stale-gen guard failed: {r.stderr or r.stdout}"

"""A worker's view of a web page in Ego's signed-out profile: for pages that only show their text in a real browser.

Never the owner's profile (it holds their accounts), and read only: open an address, take the text, close.
Each read has its own task space, so workers read side by side.
"""

import json
import os
import shutil
import subprocess
import uuid

PROFILE = os.environ.get("JARVIS_WORKER_PROFILE", "Person 1")  # keep it signed out of everything

_SCRIPT = """const mine = (await profiles()).find(p => p.name === %(profile)s && !p.isDefault)
if (mine) {
  const task = await createTaskSpace(%(space)s, { profileId: mine.id })
  try {
    const page = task.page('p1')
    await page.goto(%(url)s)
    await new Promise(r => setTimeout(r, 4000))
    console.log('TEXT ' + JSON.stringify(await page.evaluate(() => [location.href, document.body.innerText.slice(0, 40000)])))
  } finally {
    await task.finish({ keep: [] })
  }
}
"""


def read(url: str) -> tuple:
    """(address it ended on, visible text), or ('', '') when Ego or the signed-out profile is not there."""
    exe = shutil.which("ego-browser")
    if not exe:
        return "", ""
    script = _SCRIPT % {"profile": json.dumps(PROFILE), "space": json.dumps(f"worker-{uuid.uuid4().hex[:8]}"),
                        "url": json.dumps(url)}
    try:
        r = subprocess.run([exe, "nodejs"], input=script, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=45, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return "", ""
    line = next((l for l in r.stdout.splitlines() if l.startswith("TEXT ")), "")
    try:
        ended, text = json.loads(line[5:])
    except (ValueError, TypeError):
        return "", ""
    return ended, text

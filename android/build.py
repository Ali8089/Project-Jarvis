"""Builds the phone app: android/out/Jarvis.apk.  Run:  .venv\\Scripts\\python.exe android\\build.py

Needs a JDK and the Android SDK (build-tools 34, platform 34) in JARVIS_ANDROID_TOOLS
(default: ~/android-tools, with jdk\\ and sdk\\ inside). No Gradle, no libraries.
The signing key is made on the first build and kept in ~/.jarvis-tokens: the phone only accepts an
update signed with the same one.
"""

import os
import secrets
import shutil
import subprocess
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS = Path(os.environ.get("JARVIS_ANDROID_TOOLS") or Path.home() / "android-tools")
JAVA = TOOLS / "jdk" / "bin"
BUILD = TOOLS / "sdk" / "build-tools" / "34.0.0"
ANDROID = TOOLS / "sdk" / "platforms" / "android-34" / "android.jar"
KEYSTORE = Path.home() / ".jarvis-tokens" / "android.keystore"
PASSWORD = KEYSTORE.with_suffix(".password")


def run(*args) -> None:
    subprocess.run([str(a) for a in args], check=True)


def main() -> None:
    out, work = HERE / "out", HERE / "out" / "work"
    shutil.rmtree(work, ignore_errors=True)
    (work / "res" / "drawable-nodpi").mkdir(parents=True)
    shutil.copy(HERE.parent / "jarvis" / "ui" / "icon-512.png", work / "res" / "drawable-nodpi" / "icon.png")

    # the reminder timing is checked first (it is the one part that runs on the laptop)
    run(JAVA / "javac.exe", "--release", "11", "-d", work / "test", HERE / "src" / "com" / "jarvis" / "app" / "Due.java",
        HERE / "test" / "DueTest.java")
    run(JAVA / "java.exe", "-cp", work / "test", "com.jarvis.app.DueTest")

    run(BUILD / "aapt2.exe", "compile", "--dir", work / "res", "-o", work / "res.zip")
    run(BUILD / "aapt2.exe", "link", "-o", work / "plain.apk", "-I", ANDROID, "--manifest", HERE / "AndroidManifest.xml",
        "--min-sdk-version", "29", "--target-sdk-version", "34", "--version-code", "6", "--version-name", "1.5",
        work / "res.zip")
    run(JAVA / "javac.exe", "-nowarn", "--release", "11", "-classpath", ANDROID, "-d", work / "classes",
        *(HERE / "src").rglob("*.java"))
    (work / "dex").mkdir()
    run(JAVA / "java.exe", "-cp", BUILD / "lib" / "d8.jar", "com.android.tools.r8.D8", "--release", "--min-api", "29",
        "--lib", ANDROID, "--output", work / "dex", *(work / "classes").rglob("*.class"))
    with zipfile.ZipFile(work / "plain.apk", "a", zipfile.ZIP_DEFLATED) as apk:
        apk.write(work / "dex" / "classes.dex", "classes.dex")
    run(BUILD / "zipalign.exe", "-f", "4", work / "plain.apk", work / "aligned.apk")

    if not KEYSTORE.is_file():
        KEYSTORE.parent.mkdir(exist_ok=True)
        PASSWORD.write_text(secrets.token_urlsafe(24), encoding="ascii")
        run(JAVA / "keytool.exe", "-genkeypair", "-keystore", KEYSTORE, "-storepass:file", PASSWORD, "-alias", "jarvis",
            "-keyalg", "RSA", "-keysize", "3072", "-validity", "10000", "-dname", "CN=Jarvis")
    run(JAVA / "java.exe", "-jar", BUILD / "lib" / "apksigner.jar", "sign", "--ks", KEYSTORE, "--ks-pass",
        f"file:{PASSWORD}", "--out", out / "Jarvis.apk", work / "aligned.apk")
    run(JAVA / "java.exe", "-jar", BUILD / "lib" / "apksigner.jar", "verify", out / "Jarvis.apk")
    shutil.rmtree(work, ignore_errors=True)
    (out / "Jarvis.apk.idsig").unlink(missing_ok=True)
    print(f"built {out / 'Jarvis.apk'} ({(out / 'Jarvis.apk').stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()

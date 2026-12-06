"""Debug: inspect kscweather.ksc.nasa.gov's TLS chain."""
import subprocess


def run(out):
    r = subprocess.run("echo | openssl s_client -connect kscweather.ksc.nasa.gov:443 -servername kscweather.ksc.nasa.gov -showcerts 2>&1 | head -80; "
                       "echo ====; echo | openssl s_client -connect kscweather.ksc.nasa.gov:443 -servername kscweather.ksc.nasa.gov 2>/dev/null | openssl x509 -noout -subject -issuer -dates -ext authorityInfoAccess,subjectAltName 2>&1",
                       shell=True, capture_output=True, text=True, timeout=60)
    (out / "cert.txt").write_text(r.stdout + r.stderr)
    return (r.stdout + r.stderr)[-3000:]

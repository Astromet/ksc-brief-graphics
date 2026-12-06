"""Debug: fetch the missing intermediate and check the chain against certifi's roots."""
import subprocess


def run(out):
    cmd = r"""
set -x
CA=$(python -c 'import certifi;print(certifi.where())')
curl -fsS -o int.der http://crt.sectigo.com/EntrustOVTLSIssuingRSACA2.crt
openssl x509 -inform DER -in int.der -out int.pem
openssl x509 -in int.pem -noout -subject -issuer -dates -fingerprint -sha256
openssl verify -CAfile "$CA" int.pem
cat "$CA" int.pem > bundle.pem
echo | openssl s_client -connect kscweather.ksc.nasa.gov:443 -servername kscweather.ksc.nasa.gov 2>/dev/null | openssl x509 -out leaf.pem
openssl verify -CAfile "$CA" -untrusted int.pem leaf.pem
python -c "import requests;r=requests.get('https://kscweather.ksc.nasa.gov/wxarchive/Rainfall/Past24hr',verify='bundle.pem',timeout=60);print('requests with bundle:',r.status_code,len(r.text))"
"""
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=120, executable="/bin/bash")
    (out / "cert.txt").write_text(r.stdout + r.stderr)
    try:
        (out / "int.pem").write_text(open("int.pem").read())
    except OSError:
        pass
    return (r.stdout + r.stderr)[-3000:]

import urllib.request
import urllib.error

try:
    print(urllib.request.urlopen("http://localhost:80/api/fs").read().decode("utf-8"))
except urllib.error.HTTPError as e:
    print(e.read().decode("utf-8"))

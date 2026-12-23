# SPDX-License-Identifier: MIT
"""Reaches the api over the deployment's edge network as cloudflared does: at the routes'
service URL, given as its argument (deploy/README.md, Setting it up), with each name that the
api serves as the Host, which the tunnel passes on as the client sent it. A name that the api
does not serve is refused, which shows that the names are what the api judged.

CI's Deployment job runs it in a container of the cloud's image on that network, with the
deployment's local.toml, so that it reads the names as the api does."""

import http.client
import os
import sys
import urllib.parse

from ai_cloud.entry.hosts import addresses, names
from ai_cloud.entry.settings import CloudSettings
from ai_cloud.shared.config import load_config

PATH = "/health"
# A name that no one serves (RFC 2606, ".invalid"), which the api answers with 400
# (entry/hosts.py, HostRouting).
UNSERVED = "unserved.invalid"


def main(url: str) -> int:
    target = urllib.parse.urlsplit(url)
    assert target.scheme == "http" and target.hostname, url
    settings = CloudSettings.from_config(load_config(os.environ["AI_CLOUD_ENVIRONMENT"]))
    expected = dict.fromkeys(names(addresses(settings)), 200) | {UNSERVED: 400}
    failed = False
    for name, wanted in expected.items():
        connection = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
        try:
            connection.request("GET", PATH, headers={"Host": name})
            status = connection.getresponse().status
        finally:
            connection.close()
        print(f"{name}: {status}")
        failed |= status != wanted
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))

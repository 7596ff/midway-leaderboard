#!/usr/bin/env python3
"""Upload only the loopback top-100 snapshot to a GitHub Pages source branch."""
import argparse
import base64
import json
import os
import re
import stat
from urllib.request import Request, HTTPRedirectHandler, build_opener, urlopen
from urllib.error import HTTPError


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def token_at(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        s=os.fstat(f.fileno())
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_mode&0o077:
            raise ValueError('Token must be an owner-only regular file')
        token=f.read(1025).strip().decode('ascii')
    if not re.fullmatch(r'github_pat_[A-Za-z0-9_]{30,}',token):
        raise ValueError('Use a fine-grained GitHub token restricted to this repository')
    return token


def snapshot(raw):
    if len(raw)>256_000:
        raise ValueError('Oversized snapshot')
    data=json.loads(raw)
    if set(data)!={'updated_at','coverage_from','coverage_through','partial','matches'} or not isinstance(data['matches'],list) or not 0<len(data['matches'])<=100:
        raise ValueError('Unexpected snapshot data')
    for row in data['matches']:
        if set(row)!={'match_id','duration','start_time','players'} or any(type(row[k]) is not int for k in ('match_id','duration','start_time')) or row['duration']<=900 or not isinstance(row['players'],list) or len(row['players'])>4:
            raise ValueError('Unexpected match data')
        for p in row['players']:
            if set(p)!={'hero_id','hero','player'} or type(p['hero_id']) is not int or not isinstance(p['hero'],str) or (p['player'] is not None and not isinstance(p['player'],str)):
                raise ValueError('Unexpected roster data')
    return data


def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('repo');a.add_argument('--token-file',required=True);a.add_argument('--port',type=int,default=8146)
    args=a.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+',args.repo):a.error('Expected owner/repository')
    with urlopen(f'http://127.0.0.1:{args.port}/matches.json',timeout=5) as r:
        raw=r.read(256_001)
    snapshot(raw)
    url=f'https://api.github.com/repos/{args.repo}/contents/docs/matches.json'
    headers={'Authorization':'Bearer '+token_at(args.token_file),'Accept':'application/vnd.github+json','User-Agent':'midway-leaderboard/1','X-GitHub-Api-Version':'2022-11-28'}
    client=build_opener(NoRedirect())
    try:
        with client.open(Request(url+'?ref=main',headers=headers),timeout=12) as r:
            old=json.load(r)
        if base64.b64decode(old['content'])==raw:
            print('Published snapshot already current');return
        payload={'message':'Refresh Midway of Madness leaderboard','content':base64.b64encode(raw).decode(),'sha':old['sha'],'branch':'main'}
        req=Request(url,headers={**headers,'Content-Type':'application/json'},data=json.dumps(payload).encode(),method='PUT')
        with client.open(req,timeout=20) as r:
            print('Published snapshot commit',json.load(r)['commit']['sha'][:12])
    except HTTPError as e:
        raise SystemExit(f'GitHub refused snapshot transfer (HTTP {e.code})') from None


if __name__=='__main__':main()

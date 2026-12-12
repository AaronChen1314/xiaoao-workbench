"""Private operations storage. Response bodies and credentials never enter errors."""
import base64
import os
import re
import time
import requests


class OpsRepository:
    def __init__(self):
        self.repo = os.environ.get('GITHUB_BACKUP_REPO', '').strip()
        token = os.environ.get('GITHUB_TOKEN', '').strip()
        if not token or not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', self.repo):
            raise ValueError('OPS_REPOSITORY_CONFIG_MISSING')
        self.session = requests.Session()
        self.session.headers.update({'Authorization':'Bearer '+token, 'Accept':'application/vnd.github+json'})
        self.branch = os.environ.get('GITHUB_BACKUP_BRANCH', 'main')
        result = self.request('GET', '')
        if not result or result.get('private') is not True:
            raise ValueError('OPS_REPOSITORY_MUST_BE_PRIVATE')

    def request(self, method, path, **kwargs):
        for attempt in range(4):
            response = self.session.request(method, 'https://api.github.com/repos/'+self.repo+path,
                                            timeout=(5,30), allow_redirects=False, **kwargs)
            # Independent backup/monitor jobs can update different files on the
            # same branch simultaneously. Retry ref conflicts with the SAME
            # expected file SHA; never silently overwrite a newer state file.
            if response.status_code != 409 or method not in ('PUT','DELETE') or attempt==3:
                break
            time.sleep(2**attempt)
        if response.status_code == 404 and method == 'GET':
            return None
        if response.status_code not in (200,201,204):
            raise RuntimeError('OPS_REPOSITORY_HTTP_'+str(response.status_code))
        return response.json() if response.content else {}

    def get(self, path):
        item = self.request('GET','/contents/'+path,params={'ref':self.branch})
        if item is None:
            return None, None
        if item.get('encoding') != 'base64':
            # Contents API omits base64 for files larger than 1 MB.
            item_data = self.request('GET','/git/blobs/'+item['sha'])
        else:
            item_data = item
        return base64.b64decode(item_data['content']), item['sha']

    def put(self, path, data, *, sha=None):
        body = {'message':'ops: update '+path.rsplit('/',1)[-1], 'branch':self.branch,
                'content':base64.b64encode(data).decode()}
        if sha:
            body['sha'] = sha
        return self.request('PUT','/contents/'+path,json=body)

    def prune_complete_backups(self, latest_path, keep_recent=30, keep_months=6):
        """Keep recent snapshots plus one per month, only after a verified upload.

        Git history still retains earlier encrypted blobs; this bounds the active
        directory, not the size or lifetime of Git's history.
        """
        items = self.request('GET','/contents/complete-backups',params={'ref':self.branch}) or []
        pattern = r'email-web-complete-(\d{8})-\d{6}Z\.json\.enc'
        items = sorted((i for i in items if i.get('type')=='file' and re.fullmatch(pattern,i['name'])),
                       key=lambda i:i['name'],reverse=True)
        if latest_path not in {i['path'] for i in items}:
            raise ValueError('RETENTION_LATEST_BACKUP_MISSING')
        keep = {i['path'] for i in items[:keep_recent]} | {latest_path}
        months = set()
        for item in items:
            month = re.fullmatch(pattern,item['name'])[1][:6]
            if month not in months and len(months)<keep_months:
                keep.add(item['path']);months.add(month)
        for item in items:
            if item['path'] not in keep:
                self.request('DELETE','/contents/'+item['path'],json={
                    'message':'ops: retain recent and monthly complete backups',
                    'branch':self.branch,'sha':item['sha']})

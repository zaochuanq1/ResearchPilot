"""One-use, short-lived consent receipts for new studies; no website credentials."""
import time
from uuid import uuid4


class ResearchAccess:
    def __init__(self,ttl=900):
        self.ttl=ttl
        self.receipts={}

    def issue(self,providers,connection_version,fingerprints):
        current=time.monotonic()
        self.receipts={k:v for k,v in self.receipts.items() if v['expires']>current}
        receipt=uuid4().hex
        self.receipts[receipt]={'providers':sorted(set(providers)),'version':connection_version,
            'fingerprints':fingerprints,'expires':current+self.ttl}
        return {'access_grant':receipt,'expires_in_seconds':self.ttl,'providers':sorted(set(providers))}

    def consume(self,receipt,providers,connection_version,fingerprints):
        record=self.receipts.get(receipt)
        if not record or record['expires']<=time.monotonic():
            raise ValueError('请先在新建研究页完成本次来源授权确认；授权已过期或已使用。')
        if record['providers']!=sorted(set(providers)) or record['version']!=connection_version or record['fingerprints']!=fingerprints:
            raise ValueError('所选来源或配置已变化，请重新检测并确认本次授权。')
        del self.receipts[receipt]

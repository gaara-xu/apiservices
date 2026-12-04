# -*- coding: utf-8 -*-
"""在 apiserver 容器内验收页面及该入口的本地 JS、CSS。"""
from __future__ import print_function
import hashlib
import os
import sys
try:
    from HTMLParser import HTMLParser
    from urlparse import urlsplit
    from urllib2 import build_opener, ProxyHandler
except ImportError:
    from html.parser import HTMLParser
    from urllib.parse import urlsplit
    from urllib.request import build_opener, ProxyHandler


class Assets(HTMLParser):
    """收集渲染入口需要加载的本地资源。"""
    def handle_starttag(self, tag, attrs):
        """识别脚本及样式表的本地引用。"""
        attrs=dict(attrs)
        url=attrs.get('src','') if tag=='script' else attrs.get('href','') if tag=='link' and attrs.get('rel')=='stylesheet' else ''
        parts=urlsplit(url)
        if url and not parts.netloc and not parts.scheme:
            self.urls.append(parts.path.lstrip('/'))


def verify(root,origin=None):
    """校验构建和 Nginx 返回内容逐字节一致。"""
    parser=Assets()
    parser.urls=[]
    with open(os.path.join(root,'index.html'),'rb') as f:
        parser.feed(f.read().decode('utf8'))
    if not parser.urls:
        raise ValueError('入口没有本地脚本或样式')
    client=build_opener(ProxyHandler({}))
    for name in ['index.html']+parser.urls:
        file_path=os.path.realpath(os.path.join(root,name))
        if not file_path.startswith(os.path.realpath(root)+os.sep):
            raise ValueError('资源超出目录')
        with open(file_path,'rb') as f:
            data=f.read()
        if not data or (origin and hashlib.sha256(client.open(origin+'/'+name,timeout=8).read()).digest()!=hashlib.sha256(data).digest()):
            raise ValueError('资源验收失败 '+name)


if __name__=='__main__':
    verify(*sys.argv[1:])

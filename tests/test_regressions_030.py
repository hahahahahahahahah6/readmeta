import base64
import csv
import hashlib
import io
import tarfile
import zipfile

import pytest

from readmeta.check import check_description, check_html, check_text, read_artifact
from readmeta.fix import fix_description, fixed_artifact_name, rewrite_artifact
from readmeta.cli import main


def test_text_forms_and_matching_fixes():
    text = '''![x](<docs/shot.png>) [y](<docs/a b.md>) [x](docs/a.md (title))
[![alt](img.png)](docs/page.md)
![alt][logo] ![icon]
[logo]: <docs/logo>
[icon]: docs/icon
<a href='docs/a'>a</a><source src=docs/v srcset="data:image/png;base64,abc 1x, docs/b 2x">
`guide <docs/guide.rst>`_ `x <docs/a.rst>`__
.. figure:: docs/f.png
   :target: docs/page.md
'''
    findings = check_text(text)
    fixed, rewrites = fix_description('text/markdown', text, repo='o/r')
    assert len(findings) == len(rewrites) == 14
    assert not check_text(fixed)
    assert '<https://github.com/o/r/blob/main/docs/a%20b.md>' in fixed
    assert '[logo]: <https://raw.githubusercontent.com/o/r/main/docs/logo>' in fixed
    assert 'data:image/png;base64,abc 1x' in fixed
    assert '(title)' in fixed


def test_masks_fences_comments_and_exact_attributes():
    text = '''<!-- <img src="no"> -->
````python
```
[x](no)
`````
~~~~
~~~
[x](no)
~~~~
<img data-src="no" title="src=no" srcset="data:image/png;base64,a,b 1x, yes 2x" src='ok'>
'''
    assert [f.target for f in check_text(text)] == ['yes', 'ok']
    fixed, changes = fix_description('text/markdown', text, repo='o/r')
    assert len(changes) == 2 and 'data-src="no"' in fixed and '<!-- <img src="no"> -->' in fixed
    html = '<!-- <a href="no"> -->' + text.splitlines()[-1]
    assert sorted(f.target for f in check_html(html)) == ['ok', 'yes']
    assert len(fix_description('text/html', html, repo='o/r')[1]) == 2


def test_anchors_and_schemes():
    text = '''<h2 id="setup">Hi</h2><a name="install"></a>
> ## [Install](https://e.com) `pip`
>> ## Café
[a](#setup) [b](#install) [c](#install-pip) [d](#caf%C3%A9)
[j](javascript:hello) [u](urn:thing) [b](blob:abc) [w](C:/path)
'''
    assert [f.target for f in check_text(text)] == ['C:/path']
    assert [f.target for f in check_html('<h2 id="a">One</h2><h2 id="a">Two</h2><a href="#a-1">x</a>')] == ['#a-1']


@pytest.mark.parametrize('ctype,body,kinds', [
    ('text/plain', '', ['missing-description']), ('text/plain', ' UNKNOWN ', ['missing-description']),
    ('application/foo; charset=UTF-8', '[x](x)', ['unknown-content-type', 'relative-link']),
    ('text/markdown; variant=GFM', 'hello', []),
])
def test_description_findings(ctype, body, kinds):
    assert [f.kind for f in check_description(ctype, body, 's')] == kinds
    fix_description(ctype, body, repo='o/r')


@pytest.mark.parametrize('ext,mode', [('.tar.gz','w:gz'),('.TGZ','w:gz'),('.Tar.Bz2','w:bz2'),('.tar.xz','w:xz'),('.TAR','w:')])
def test_tar_formats_and_members(tmp_path, ext, mode):
    src = tmp_path / ('a' + ext)
    with tarfile.open(src, mode) as t:
        for name, data in [('p/PKG-INFO', b'Name: a\nVersion: 1\nDescription-Content-Type: text/markdown\n\n[x](x)'), ('dup', b'one'), ('dup', b'two')]:
            ti = tarfile.TarInfo(name); ti.size = len(data); t.addfile(ti, io.BytesIO(data))
        for typ in (tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE):
            ti = tarfile.TarInfo('link' + str(typ)); ti.type = typ; ti.linkname = 'dup'; t.addfile(ti)
    dst = tmp_path / fixed_artifact_name(src.name)
    rewrite_artifact(str(src), str(dst), repo='o/r')
    assert not check_description('text/markdown', read_artifact(str(dst))[3], 's')
    with tarfile.open(dst, 'r:*') as t:
        members = t.getmembers()
        assert len(members) == 6
        assert [t.extractfile(m).read() for m in members[1:3]] == [b'one', b'two']
        assert [m.type for m in members[3:]] == [tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE]
    assert dst.name.endswith(ext)


def test_wheel_record_and_legacy_description(tmp_path):
    src = tmp_path / 'a.WHL'; meta = 'a.dist-info/METADATA'; record = 'a.dist-info/RECORD'
    with zipfile.ZipFile(src, 'w') as z:
        z.writestr(meta, 'Name: a\nVersion: 1\nDescription-Content-Type: text/markdown\nDescription: [x](docs/a)\n\n')
        z.writestr(record, '"x,y",sha256=old,1\n'+meta+',old,1\n'+record+',,\n')
    assert read_artifact(str(src))[3] == '[x](docs/a)'
    dst = tmp_path / fixed_artifact_name(src.name)
    rewrite_artifact(str(src), str(dst), repo='o/r')
    assert 'https://github.com/o/r/blob/main/docs/a' in read_artifact(str(dst))[3]
    with zipfile.ZipFile(dst) as z:
        data = z.read(meta); rows = list(csv.reader(io.StringIO(z.read(record).decode())))
        assert rows[0] == ['x,y', 'sha256=old', '1']
        assert rows[1][1:] == ['sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b'=').decode(), str(len(data))]
        assert rows[2] == [record, '', '']


def test_fix_unfixable_cli(tmp_path):
    src = tmp_path / 'a.whl'
    with zipfile.ZipFile(src, 'w') as z:
        z.writestr('a.dist-info/METADATA', 'Name: a\nVersion: 1\nDescription-Content-Type: application/foo\n\n')
    assert main(['check', str(src), '--fix', '--repo', 'o/r']) == 1


def test_windows_path_is_rewritten():
    fixed, rewrites = fix_description('text/markdown', '[x](C:/path)', repo='o/r')
    assert len(rewrites) == 1 and fixed == '[x](https://github.com/o/r/blob/main/C:/path)'
    assert not check_text(fixed)


def test_duplicate_zip_members_survive(tmp_path):
    src = tmp_path / 'a.ZIP'
    with zipfile.ZipFile(src, 'w') as z:
        z.writestr('p/PKG-INFO', 'Name: a\nVersion: 1\n\n[x](x)')
        z.writestr('dup', 'one')
        with pytest.warns(UserWarning):
            z.writestr('dup', 'two')
    dst = tmp_path / fixed_artifact_name(src.name)
    with pytest.warns(UserWarning):
        rewrite_artifact(str(src), str(dst), repo='o/r')
    with zipfile.ZipFile(dst) as z:
        assert [z.read(i) for i in z.infolist() if i.filename == 'dup'] == [b'one', b'two']

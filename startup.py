"""Compact, dependency-free startup diagnostics."""
import importlib.metadata as packages
import shutil, subprocess, sys, textwrap


def version_rows(version, distributions):
    yield 'APPLICATION', 'OpenPodcast', version
    yield 'RUNTIME', 'Python', sys.version.split()[0]
    for name, package in distributions:
        try:
            installed = packages.version(package)
        except Exception:
            installed = 'n/a'
        group = ('SERVER' if package in ('fastapi','uvicorn','websockets','python-multipart') else
                 'UTILITIES' if package in ('python-dotenv','httpx','httpx2') else 'AUTH')
        yield group, name, installed
    for tool in ('ffmpeg','ffprobe'):
        try:
            r = subprocess.run([tool, '-version'], capture_output=True, text=True, timeout=4, check=True)
            value = (r.stdout or r.stderr).splitlines()[0].split()[2]
        except Exception:
            value = 'n/a'
        yield 'AUDIO TOOLS', tool, value


def banner(version, distributions, width=None):
    groups = {}
    for key, name, value in version_rows(version, distributions):
        groups.setdefault(key, []).append((name, str(value or 'n/a').encode('ascii','replace').decode()))
    terminal=max(20,min(120,int(width or shutil.get_terminal_size((80,24)).columns)))
    if terminal < 48:
        lines=textwrap.wrap('OPEN PODCAST - STARTUP',width=terminal)
        for group,components in groups.items():
            lines.extend(textwrap.wrap('+ '+group,width=terminal,break_long_words=True,break_on_hyphens=False))
            for name,value in components:
                wrapped=textwrap.wrap(name+': '+value,width=max(8,terminal-2),break_long_words=True,break_on_hyphens=False) or ['']
                lines.append('| '+wrapped[0])
                lines.extend('  '+part for part in wrapped[1:])
        return '\n'.join(lines)
    rows = [('GROUP','COMPONENT','VERSION')]
    for key, group in groups.items():
        rows.extend((key if not i else '', name, value) for i,(name,value) in enumerate(group))
    payload=terminal-10
    a,b,c = (max(map(len, col)) for col in zip(*rows))
    wa=max(1,min(a,max(1,payload//4)))
    wb=max(1,min(b,max(1,payload//3)))
    wc=max(1,payload-wa-wb)
    # The version column gets the remaining width; textwrap keeps exceptionally
    # long dynamic package/version values inside the terminal's column budget.
    widths=(wa,wb,wc)
    rule = '+'+'+'.join('-'*(n+2) for n in widths)+'+'
    lines = ['OPEN PODCAST - STARTUP',rule]
    for i,row in enumerate(rows):
        if i and row[0]: lines.append(rule)
        parts = [textwrap.wrap(v,n,break_on_hyphens=False) for v,n in zip(row,widths)]
        for j in range(max(map(len,parts))):
            lines.append('| '+' | '.join((p[j] if j<len(p) else '').ljust(n) for p,n in zip(parts,widths))+' |')
    return '\n'.join(lines+[rule])

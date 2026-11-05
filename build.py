#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
VOODO ERP Build Script
Concatenates src/ files into index.html

Usage:
  python build.py                      -> build the VOODO deployment (repo root)
  python build.py --watch              -> watch and rebuild on changes
  python build.py --customer NAME      -> build customers/NAME.json into dist/NAME/
  python build.py --customer x.json    -> same, from a config file at any path

A customer build is a self-contained folder: the app, its own Firebase project
id baked in, the Firestore rules generated for that customer (owner email
substituted, side-project rules removed) and a .firebaserc pointing at THEIR
project - so `firebase deploy` run inside it can never touch another
customer's project.
"""

import os, re, sys, json, time, glob, shutil, html

SRC_DIR      = 'src'
TEMPLATE     = os.path.join(SRC_DIR, 'template.html')
CSS_DIR      = os.path.join(SRC_DIR, 'css')
JS_DIR       = os.path.join(SRC_DIR, 'js')
OUTPUT       = 'index.html'

CSS_PLACEHOLDER = '<!-- BUILD:CSS -->'
JS_PLACEHOLDER  = '<!-- BUILD:JS -->'
CONFIG_PLACEHOLDER = '/*BUILD:APP_CONFIG*/{}'

CUSTOMERS_DIR    = 'customers'
DEFAULT_CUSTOMER = 'voodo'
DIST_DIR         = 'dist'
# Served as-is next to index.html. sw.js and manifest.json use relative or
# root-absolute paths, so they work unchanged at a customer's domain root.
STATIC_FILES = ['manifest.json', 'sw.js', 'icon-192.png', 'icon-512.png']

# Pages verified to have zero inbound calls from the always-loaded "core"
# code (no other module reads their functions unconditionally, no Firestore
# listener calls into them without a visibility guard). Their scripts are
# written as separate chunk files and lazy-loaded on first visit instead of
# being inlined into index.html — see _loadChunk()/showPage() in 25-navigation.js.
# Do NOT add a file here without re-checking for cross-file calls the way
# these four were checked (grep every other src/js/*.js for its function
# names) — an unverified addition can silently break navigation app-wide.
LAZY_CHUNKS = {
    '93-accounting.js':     'chunk-accounting.js',
    '95-warehouse.js':      'chunk-warehouse.js',
    '75-purchases.js':      'chunk-purchases.js',
    '110-helpdesk.js':      'chunk-helpdesk.js',
    '115-pivot-reports.js': 'chunk-pivot.js',
    '120-data-migration.js': 'chunk-migration.js',
    '125-strategic-analytics.js': 'chunk-analytics.js',
}


# -- Customer config ---------------------------------------------------

FIREBASE_KEYS = ['apiKey', 'authDomain', 'projectId', 'storageBucket',
                 'messagingSenderId', 'appId']


def load_customer(arg):
    path = arg if arg.endswith('.json') else os.path.join(CUSTOMERS_DIR, arg + '.json')
    if not os.path.exists(path):
        sys.exit('Customer config not found: ' + path)
    with open(path, encoding='utf-8') as fh:
        try:
            return json.load(fh), path
        except ValueError as e:
            sys.exit('%s is not valid JSON: %s' % (path, e))


def validate_config(cfg, path):
    """Refuse to build a config that would produce a wrong-but-running app.

    The dangerous failure here is not a crash, it is a build that works: an
    unfilled placeholder Firebase project makes the app run silently offline,
    and a wrong owner email locks the real owner out of the whole system.
    """
    errs = []
    name = cfg.get('name', '')
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', name or ''):
        errs.append('name: lowercase letters, digits and dashes only (used as the folder name)')

    fb = cfg.get('firebase') or {}
    for k in FIREBASE_KEYS:
        v = fb.get(k)
        if not isinstance(v, str) or not v.strip():
            errs.append('firebase.%s is missing' % k)
        elif 'REPLACE_ME' in v:
            errs.append('firebase.%s still holds the REPLACE_ME placeholder' % k)

    hosts = cfg.get('prodHosts')
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h.strip() for h in hosts):
        errs.append('prodHosts must list at least one hostname')
    elif any('REPLACE_ME' in h or '/' in h or ':' in h for h in hosts):
        errs.append('prodHosts must be bare hostnames (no https://, no path)')

    owner = cfg.get('ownerEmail', '')
    if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', owner or '') or owner != owner.lower():
        errs.append('ownerEmail must be a lowercase email address')

    base = cfg.get('baseBranches')
    if not isinstance(base, list) or not all(isinstance(b, str) and re.fullmatch(r'wh|b\d+', b) for b in base):
        errs.append('baseBranches must be ids like "wh", "b1", "b2"')
    else:
        for need in ('b1', 'wh'):
            if need not in base:
                errs.append('baseBranches must include "%s" (the app assumes it exists)' % need)
        names = cfg.get('branchNames') or {}
        for b in base:
            if not isinstance(names.get(b), str) or not names[b].strip():
                errs.append('branchNames is missing a name for "%s"' % b)

    for k in ('defaultSalespeople', 'categories', 'families'):
        v = cfg.get(k)
        if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
            errs.append('%s must be a list of non-empty strings (it may be empty)' % k)

    if not isinstance(cfg.get('sideProjectRules', False), bool):
        errs.append('sideProjectRules must be true or false')

    if errs:
        sys.exit('Invalid customer config %s:\n  - %s' % (path, '\n  - '.join(errs)))


def client_config(cfg):
    """Only what the browser needs. name/sideProjectRules stay build-side."""
    keys = ['firebase', 'prodHosts', 'ownerEmail', 'defaultSalespeople',
            'baseBranches', 'branchNames', 'categories', 'families']
    out = json.dumps({k: cfg[k] for k in keys}, ensure_ascii=False)
    # The config is inlined into a <script> element: a "</" inside any value
    # would otherwise close it early.
    return out.replace('</', '<\\/')


# -- Source assembly ---------------------------------------------------

def collect_css():
    files = []
    main = os.path.join(CSS_DIR, 'styles.css')
    if os.path.exists(main):
        files.append(main)
    for f in sorted(glob.glob(os.path.join(CSS_DIR, '*.css'))):
        if f != main:
            files.append(f)
    parts = []
    for f in files:
        with open(f, encoding='utf-8') as fh:
            parts.append(fh.read())
    return '\n'.join(parts)


def collect_js(cfg):
    parts = []
    for f in sorted(glob.glob(os.path.join(JS_DIR, '*.js'))):
        if os.path.basename(f) in LAZY_CHUNKS:
            continue
        with open(f, encoding='utf-8') as fh:
            text = fh.read()
        if CONFIG_PLACEHOLDER in text:
            text = text.replace(CONFIG_PLACEHOLDER, client_config(cfg))
        parts.append(text)
    return '\n'.join(parts)


def _options(values, indent):
    return '\n'.join('%s<option value="%s">%s</option>' % (
        indent, html.escape(v, quote=True), html.escape(v[0].upper() + v[1:]))
        for v in values)


def inject_options(page, cfg):
    """Fill the category/family <select> blocks. One placeholder per block,
    indented to match, so a config identical to the old hardcoded lists
    reproduces the old markup exactly."""
    for marker, key in (('CATEGORY_OPTIONS', 'categories'), ('FAMILY_OPTIONS', 'families')):
        pat = re.compile(r'^([ \t]*)<!-- BUILD:%s -->[ \t]*\r?\n' % marker, re.M)

        def fill(m, key=key):
            vals = cfg[key]
            return (_options(vals, m.group(1)) + '\n') if vals else ''
        page = pat.sub(fill, page)
    return page


def render_html(cfg):
    with open(TEMPLATE, encoding='utf-8') as fh:
        page = fh.read()
    page = inject_options(page, cfg)
    page = page.replace(CSS_PLACEHOLDER, collect_css())
    page = page.replace(JS_PLACEHOLDER, collect_js(cfg))
    return page


def chunk_texts():
    for src_name, out_name in LAZY_CHUNKS.items():
        with open(os.path.join(JS_DIR, src_name), encoding='utf-8') as fh:
            yield out_name, fh.read()


# -- Firestore rules, per customer -------------------------------------

SIDE_BLOCK = re.compile(r'[ \t]*// @@BEGIN side-project.*?// @@END side-project[^\n]*\n', re.S)


def generate_rules(cfg):
    """firestore.rules is the single tested source. A customer's copy differs
    in exactly two ways: their owner email, and no side-project collections."""
    with open('firestore.rules', encoding='utf-8') as fh:
        rules = fh.read()
    src_cfg, _ = load_customer(DEFAULT_CUSTOMER)
    source_owner = src_cfg['ownerEmail']

    if rules.count('@@BEGIN') != rules.count('@@END'):
        sys.exit('firestore.rules: unbalanced @@BEGIN/@@END side-project markers')
    if not cfg.get('sideProjectRules', False):
        rules = SIDE_BLOCK.sub('', rules)
        if 'china_pricing' in rules:
            sys.exit('firestore.rules: side-project rules survived stripping; check the markers')

    rules = rules.replace(source_owner, cfg['ownerEmail'])
    if "== '%s'" % cfg['ownerEmail'] not in rules:
        sys.exit('firestore.rules: owner email was not written into isOwner()')
    return rules


# -- Builds ------------------------------------------------------------

def build_root():
    """The VOODO deployment: index.html and chunks at the repo root, exactly
    where GitHub Pages and Vercel have always served them from."""
    cfg, path = load_customer(DEFAULT_CUSTOMER)
    validate_config(cfg, path)
    page = render_html(cfg)
    with open(OUTPUT, 'w', encoding='utf-8') as fh:
        fh.write(page)
    for out_name, text in chunk_texts():
        with open(out_name, 'w', encoding='utf-8') as fh:
            fh.write(text)
    chunk_sizes = ', '.join('%s %sb' % (n, format(os.path.getsize(n), ',')) for n in LAZY_CHUNKS.values())
    print('Built %s (%s bytes) + chunks: %s' % (OUTPUT, format(len(page), ','), chunk_sizes))


def build_customer(arg):
    cfg, path = load_customer(arg)
    validate_config(cfg, path)
    out = os.path.join(DIST_DIR, cfg['name'])
    if os.path.isdir(out):
        shutil.rmtree(out)          # never leave a previous build's stale files behind
    os.makedirs(out)

    page = render_html(cfg)
    with open(os.path.join(out, 'index.html'), 'w', encoding='utf-8') as fh:
        fh.write(page)
    for out_name, text in chunk_texts():
        with open(os.path.join(out, out_name), 'w', encoding='utf-8') as fh:
            fh.write(text)
    for f in STATIC_FILES:
        shutil.copy(f, os.path.join(out, f))

    with open(os.path.join(out, 'firestore.rules'), 'w', encoding='utf-8') as fh:
        fh.write(generate_rules(cfg))
    with open(os.path.join(out, 'firebase.json'), 'w', encoding='utf-8') as fh:
        json.dump({'firestore': {'rules': 'firestore.rules'}}, fh, indent=2)
        fh.write('\n')
    with open(os.path.join(out, '.firebaserc'), 'w', encoding='utf-8') as fh:
        json.dump({'projects': {'default': cfg['firebase']['projectId']}}, fh, indent=2)
        fh.write('\n')

    print('Built customer "%s" -> %s/' % (cfg['name'], out))
    print('  Firebase project : ' + cfg['firebase']['projectId'])
    print('  Owner            : ' + cfg['ownerEmail'])
    print('  Production hosts : ' + ', '.join(cfg['prodHosts']))
    print('  Deploy the rules : cd %s ; firebase deploy --only firestore:rules' % out)


def build():
    build_root()


def watch():
    print('Watching src/ for changes... (Ctrl+C to stop)')
    last = {}
    while True:
        changed = False
        paths = glob.glob(os.path.join(SRC_DIR, '**'), recursive=True) + glob.glob(os.path.join(CUSTOMERS_DIR, '*.json'))
        for f in paths:
            if os.path.isfile(f):
                mtime = os.path.getmtime(f)
                if last.get(f) != mtime:
                    last[f] = mtime
                    changed = True
        if changed:
            try:
                build()
            except SystemExit as e:
                print('Build error: %s' % e)
            except Exception as e:
                print('Build error: %s' % e)
        time.sleep(1)


if __name__ == '__main__':
    if '--watch' in sys.argv:
        watch()
    elif '--customer' in sys.argv:
        i = sys.argv.index('--customer')
        if i + 1 >= len(sys.argv):
            sys.exit('--customer needs a name or a path to a .json file')
        build_customer(sys.argv[i + 1])
    else:
        build()

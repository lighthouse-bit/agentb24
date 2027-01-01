"""Builds the shared look of the site from scripts/site-data.json. Safe to run as often as you like:  python scripts/build-ui.py
Writes the header, footer, homepage, category pages, icon sprite and search index, and links the design system on every page.
Icons come from Lucide (ISC licence). Only needed when adding one: set LUCIDE to a folder with its svg files."""
import json,re,os,glob,html,hashlib
ROOT=os.path.dirname(os.path.dirname(os.path.abspath(__file__)));os.chdir(ROOT)
D=json.load(open('scripts/site-data.json',encoding='utf8'));CATS=D['categories'];TOOLS=D['tools'];COL={c['id']:c['color'] for c in CATS};E=html.escape
CUR=' aria-current="true"'
UI='search menu x arrow-right copy refresh-cw chevron-down wrench house info'.split()
POPULAR='pdf-merger qr-code-generator image-background-remover word-counter video-compressor temp-mail password-generator url-shortener'.split()
def read(p): return open(p,encoding='utf8',newline='').read()
def write(p,s):
    if not os.path.exists(p) or read(p)!=s: open(p,'w',encoding='utf8',newline='').write(s);return 1
    return 0
def ico(n,c='ab-i'): return f'<svg class="{c}" aria-hidden="true"><use href="/assets/img/icons.svg#{n}"/></svg>'
def tile(n,cat): return f'<span class="ab-tile" style="--cat:{COL[cat]}">{ico(n)}</span>'
# icon sprite
if os.environ.get('LUCIDE'):
    need=sorted({t['icon'] for t in TOOLS.values()}|{c['icon'] for c in CATS}|set(UI));S='<svg xmlns="http://www.w3.org/2000/svg"><!-- Lucide icons, ISC License, (c) Lucide Contributors -->'
    for n in need: S+=f'<symbol id="{n}" viewBox="0 0 24 24">'+re.sub(r'\s+',' ',re.search(r'<svg[^>]*>([\s\S]*)</svg>',read(f"{os.environ['LUCIDE']}/{n}.svg"))[1]).strip()+'</symbol>'
    write('assets/img/icons.svg',S+'</svg>\n')
have=set(re.findall(r'symbol id="([^"]+)"',read('assets/img/icons.svg')));assert not ({t['icon'] for t in TOOLS.values()}-have)
# search index
idx=[dict(s=s,n=t['name'],d=t['about'],c=next(c['name'] for c in CATS if c['id']==t['cat']),i=t['icon'],k=COL[t['cat']],**({'p':1} if s in POPULAR else {})) for s,t in TOOLS.items()]
write('assets/js/tools-index.js','window.AB_TOOLS='+json.dumps(idx,ensure_ascii=False,separators=(',',':'))+';\n')
V=hashlib.md5(b''.join(open(p,'rb').read().replace(b'\r',b'') for p in('assets/css/site.css','assets/js/site.js','assets/js/tools-index.js','assets/img/icons.svg'))).hexdigest()[:8]
def header(cat):
    nav=[('PDF','pdf'),('Images','image'),('Audio and video','media'),('Text','text')];page={c['id']:c['page'] for c in CATS}
    return ('<header class="ab-head"><div class="ab-wrap ab-bar">'
    f'<a class="ab-logo" href="/"><i>{ico("wrench")}</i>AgentB24</a><nav class="ab-nav" aria-label="Main"><button type="button" class="ab-keep" data-mega aria-expanded="false" aria-controls="ab-mega">All tools {ico("chevron-down")}</button>'
    +''.join(f'<a href="/tools/{page[k]}.html"{CUR if k==cat else ""}>{n}</a>' for n,k in nav)+'<a href="/about.html">About</a></nav>'
    f'<button type="button" class="ab-find" data-search aria-label="Search tools">{ico("search")}<span>Search</span><kbd>/</kbd></button><button type="button" class="ab-burger" data-mega aria-expanded="false" aria-controls="ab-mega" aria-label="Menu">{ico("menu")}</button></div>'
    '<div class="ab-mega" id="ab-mega" hidden><div class="ab-wrap">'+''.join(f'<a href="/tools/{c["page"]}.html">{tile(c["icon"],c["id"])}<span>{E(c["name"])}<small>{len(c["tools"])} tools</small></span></a>' for c in CATS)+'<a class="ab-plain" href="/about.html">About AgentB24</a></div></div></header>')
def footer():
    col=lambda h,L:f'<div><h2>{h}</h2><ul>'+''.join(f'<li><a href="{u}">{E(n)}</a></li>' for n,u in L)+'</ul></div>'
    c=[(x['name'],f'/tools/{x["page"]}.html') for x in CATS];p=[(TOOLS[s]['name'],f'/tools/{s}.html') for s in POPULAR]
    return ('<footer class="ab-foot"><div class="ab-wrap"><div class="ab-top"><div class="ab-brand">'f'<a class="ab-logo" href="/"><i>{ico("wrench")}</i>AgentB24</a><p>Free tools for everyday jobs. Open one, use it and get on with your day.</p></div>'
    +col('Categories',c[:5])+col('More categories',c[5:])+col('Handy tools',p[:6])+col('AgentB24',[('About us','/about.html'),('Contact','/about.html#contact'),('Privacy policy','/privacy-policy.html')])
    +'</div><div class="ab-end"><span>© 2027 AgentB24</span><span>Free to use, no sign-up</span></div></div></footer>')
EMO=r'(?:[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u231A-\u23FF]\uFE0F?\u200D?)+\s*'
def shared(s,slug,cat,hub=False):
    # a comment opened around an old ad box contained another comment, so its tail (and stray closing tags) showed on the page
    s=re.sub(r'<!--\s*<div(?:(?!-->)[\s\S])*?<!--(?:(?!-->)[\s\S])*?-->(?:(?!<!--)[\s\S])*?-->','',s)
    s=re.sub(r'<!--\s*<div class="sidebar-ad">(?:(?!-->)[\s\S])*?-->','',s)
    b=s.index('<body');h=s.index('<header',b);e=s.index('</header>',h)+9;s=s[:h]+header(cat)+s[e:]
    f=s.rindex('<footer');e=s.index('</footer>',f)+9;s=s[:f]+footer()+s[e:]
    s=re.sub(r'<body([^>]*?)(?: data-cat="[^"]*")?(?: data-hub)?(?: style="--cat:[^"]*")?>',lambda m:f'<body{m[1]}'+(f' data-cat="{cat}"' if cat else '')+(' data-hub' if hub else '')+(f' style="--cat:{COL[cat]}"' if cat else '')+'>',s,count=1)
    s=re.sub(r'\n?<!-- UI --><[\s\S]*?<!-- /UI -->','',s)
    s=s.replace('</head>',f'<!-- UI --><link rel="stylesheet" href="/assets/css/site.css?v={V}"><!-- /UI -->\n</head>',1)
    i=s.rindex('</body>');extra='<script src="/assets/vendor/qrcode.min.js"></script>' if slug=='index' else ''
    s=s[:i].rstrip()+f'\n<!-- UI -->{extra}<script src="/assets/js/tools-index.js?v={V}"></script><script src="/assets/js/site.js?v={V}"></script><!-- /UI -->\n'+s[i:]
    b=s.index('</header>');f=s.rindex('<footer');m=re.sub(r'(<h[1-4][^>]*>\s*)'+EMO,r'\1',s[b:f])
    m=re.sub(r'(<div class="related-tools">[\s\S]*?</ul>)',lambda g:re.sub(r'(<a [^>]*>\s*|<li[^>]*>\s*)'+EMO,r'\1',g[1]),m)
    return s[:b]+m+s[f:]
def hubmain(c):
    cards=''.join(f'\n      <a class="hub-tool-card" href="/tools/{s}.html">{tile(TOOLS[s]["icon"],c["id"])}<h2>{E(TOOLS[s]["name"])}</h2><p>{E(TOOLS[s]["about"])}</p><b>Open {ico("arrow-right")}</b></a>' for s in c['tools'])
    return f'<div class="hub-container"><div class="hub-tools-grid">{cards}\n    </div></div>'
changed=0;pages=['index.html','about.html','privacy-policy.html']+[p.replace('\\','/') for p in sorted(glob.glob('tools/*.html'))];hubs={c['page']:c for c in CATS}
for p in pages:
    s=read(p);slug=os.path.basename(p)[:-5]
    if slug=='index':
        home=read('scripts/home.html').replace('\r','').replace('{{COUNT}}',str(len(TOOLS))).replace('{{CHIPS}}',''.join(f'<a href="#{c["id"]}" style="--cat:{c["color"]}">{ico(c["icon"])}{E(c["name"])}</a>' for c in CATS))
        home=home.replace('{{CATS}}','\n'.join(f'<section class="hm-cat" id="{c["id"]}" style="--cat:{c["color"]}"><a class="hm-side" href="/tools/{c["page"]}.html"><h2>{E(c["name"])}</h2><p>{E(c["about"])}</p><b>See all {len(c["tools"])} {ico("arrow-right")}</b>{ico(c["icon"])}</a><div class="hm-list">'+''.join(f'<a href="/tools/{t}.html"><span class="ab-tile">{ico(TOOLS[t]["icon"])}</span><span>{E(TOOLS[t]["name"])}<small>{E(TOOLS[t]["about"])}</small></span></a>' for t in c['tools'] if TOOLS[t]['cat']==c['id'])+'</div></section>' for c in CATS))
        home=re.sub(r'\{\{i:([a-z-]+)\}\}',lambda m:ico(m[1]),home)
        a=s.index('<main');b=s.index('</main>')+7;s=s[:a]+home.strip()+s[b:];s=shared(s,slug,None)
    elif slug in hubs:
        c=hubs[slug];m=re.search(r'<div class="hub-header">[\s\S]*?</div>\s*(?=<main|<div class="hub-container)',s)
        if m:
            h1=re.search(r'<h1[^>]*>([\s\S]*?)</h1>',m[0])[1];d=re.findall(r'<p[^>]*>([\s\S]*?)</p>',m[0])[-1]
            s=s.replace(m[0],f'<div class="hub-header"><nav class="breadcrumb" aria-label="Breadcrumb"><a href="/">Home</a> / <span>{E(c["name"])}</span></nav><h1>{h1}</h1><p>{d.strip()}</p>{ico(c["icon"],"ab-big")}</div>\n',1)
        a=s.index('<main');b=s.index('</main>',a);o=s.index('>',a)+1;s=s[:o]+'\n    '+hubmain(c)+'\n'+s[b:];s=shared(s,slug,c['id'],True)
    else:
        t=TOOLS.get(slug);s=shared(s,slug,t['cat'] if t else None)
        if t:
            s=re.sub(r'<svg class="ab-big"[\s\S]*?</svg>','',s)
            s=re.sub(r'(<(?:section|div|header)[^>]*class="(?:suite-head|tool-page-header)(?: [^"]*)?"[^>]*>)',lambda m:m[1]+ico(t['icon'],'ab-big'),s,count=1)
    changed+=write(p,s)
print(len(TOOLS),'tools,',len(pages),'pages,',changed,'changed, version',V)

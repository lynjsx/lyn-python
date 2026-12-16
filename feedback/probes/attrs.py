import os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from lyn import Project, Config
d = tempfile.mkdtemp(); os.makedirs(d + "/ui/pages")
open(d + "/ui/pages/index.lynpy", "w").write('''def Index(q: str = ""):
    x = "alert(1)"
    y = "<script>alert(2)</script>"
    z = "javascript:alert(3)"
    return <div onclick={x}><iframe srcdoc={y}></iframe><object data={z}></object></div>
''')
p = Project(Config.load_file(d))
html = str(p.render_component("Index", {}))
print(html)
for name, needle in [("lowercase-on-expr", 'onclick="alert(1)"'), ("srcdoc", 'srcdoc="&lt;script&gt;'), ("object-data", 'data="javascript:')]:
    print(f"[{'VULNERABLE' if needle in html else 'ok'}] {name}")

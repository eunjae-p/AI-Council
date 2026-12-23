"""AI Council API 테스트 (실제 GPT/Claude를 호출하지 않음 — tests/fake_bin 의 가짜 CLI 사용).

실행: 저장소 루트에서  python tests/test_api.py
대화 데이터는 임시 폴더에만 만들고 끝나면 지웁니다.
"""
import json, os, sys, threading, urllib.request, urllib.parse, tempfile, pathlib, shutil
HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
T = str(HERE)  # fake_bin, fixtures 위치
tmp = pathlib.Path(tempfile.mkdtemp())
os.environ["AI_COUNCIL_DATA_DIR"] = str(tmp/"data"); os.environ["AI_COUNCIL_EXPORT_DIR"] = str(tmp/"exports")
os.environ["FAKE_LOG"] = str(tmp/"claude.log")
os.environ["AI_COUNCIL_IMAGE_DIR"] = str(tmp/"image")  # 기본 이미지 저장 폴더 (실제로는 Council 폴더의 image)
os.environ["PATH"] = str(HERE/"fake_bin") + os.pathsep + os.environ["PATH"]
os.environ["T"] = str(tmp)
sys.path.insert(0, str(ROOT))
import ai_council_web as w
_real_reveal, _real_open = w.reveal_file, w.open_folder
from council_debate import classify as debate_cls
import council_context as cc
from http.server import ThreadingHTTPServer
srv = ThreadingHTTPServer(("127.0.0.1", 0), w.Handler); port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
B = f"http://127.0.0.1:{port}"
def get(p): return json.loads(urllib.request.urlopen(B+p).read())
def post(p, body=None, raw=False):
    r = urllib.request.Request(B+p, data=json.dumps(body or {}).encode(), headers={"Content-Type":"application/json"})
    try: data = urllib.request.urlopen(r).read().decode()
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
    return [json.loads(l) for l in data.splitlines() if l] if raw else json.loads(data)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m) or (c or sys.exit(1))

ok(urllib.request.urlopen(B+"/").status == 200, "index 200")
s = get("/api/status"); ok(s["ok"] and s["cli"] == {"codex": True, "claude": True}, f"status {s}")
c1 = post("/api/conversations")["id"]; c2 = post("/api/conversations")["id"]
ok(len(get("/api/conversations")["items"]) == 2, "create+list")
# ---- 1단계 보안: Host·Origin·Content-Type 검사 ----
def raw(method, path, headers=None, body=None):
    r = urllib.request.Request(B+path, data=body, headers=headers or {}, method=method)
    try: return urllib.request.urlopen(r).status
    except urllib.error.HTTPError as e: return e.code
J = {"Content-Type":"application/json"}
ok(raw("GET", "/api/conversations", {"Host":"evil.example"})==403, "GET with a foreign Host -> 403 (DNS rebinding)")
ok(raw("GET", "/", {"Host":f"evil.example:{port}"})==403, "page itself also needs a local Host")
ok(raw("GET", "/api/conversations", {"Host":f"localhost:{port}"})==200, "GET via localhost:<port> allowed")
ok(raw("POST", "/api/conversations", {**J, "Origin":"http://evil.example"}, b"{}")==403, "POST from another origin -> 403")
ok(raw("POST", "/api/conversations", {**J, "Origin":"null"}, b"{}")==403, "POST with Origin null -> 403")
ok(raw("POST", "/api/history/clear", {**J, "Origin":f"http://localhost:{port}"}, b'{"id":"bad!"}')==400, "POST from the same origin passes the origin check")
ok(raw("POST", "/api/conversations", {"Content-Type":"text/plain"}, b"{}")==415, "JSON API without application/json -> 415")
ok(raw("POST", "/api/conversations", {**J, "Host":"evil.example"}, b"{}")==403, "POST with a foreign Host -> 403")
open(os.environ["FAKE_LOG"],"w").close()
ok(raw("POST", "/api/chat", {**J, "Origin":"https://evil.example"}, json.dumps({"question":"x","target":"claude"}).encode())==403
   and open(os.environ["FAKE_LOG"]).read()=="", "chat from another origin is refused before any model call")
ok(w.check_request("POST", "/api/shutdown", {"Host":"127.0.0.1:8765", "Content-Type":"application/json"}, 8765) is None, "updater/app shutdown request (no Origin, JSON) allowed")
ok(w.check_request("POST", "/api/upload", {"Host":"127.0.0.1:8765", "Content-Type":"image/png", "Origin":"http://127.0.0.1:8765"}, 8765) is None, "upload keeps raw file bytes")
ok(w.check_request("POST", "/api/upload", {"Host":"127.0.0.1:8765", "Content-Type":"multipart/form-data", "Origin":"http://evil.example"}, 8765)[0]==403, "cross-site upload refused")
_ui = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
_upd = (pathlib.Path(w.__file__).parent/"council_update.py").read_text(encoding="utf-8")
ok("fetch('/api/shutdown', { method:'POST', headers:{ 'Content-Type':'application/json'" in _ui and '"Content-Type": "application/json"' in _upd, "quit button and updater send JSON")
# chat both
ev = post("/api/chat", {"question":"첫 질문입니다 ComfyUI","conversation_id":c1,"target":"both","gpt_model":"gpt-6.1-sol","claude_model":"account default"}, raw=True)
types = [e["type"] for e in ev]; ok(types.count("answer")==3 and types[-1]=="done", f"agreed discussion: round1 x2 + conclusion only {types}")
d = get("/api/conversation?id="+c1); its = d["items"]
ok(its[0]["model"]=="사용자" and sorted(i["model"] for i in its[1:3])==["Claude","GPT"] and all(i.get("round")==1 for i in its[1:3])
   and its[3]["model"]=="Council" and len(its)==4, "agreed: round1 x2, conclusion (no round 2)")
ok(d["meta"]["title"]=="첫 질문입니다 ComfyUI", "auto title")
g1 = next(i for i in its if i["model"]=="GPT" and i.get("round")==1)
ok(g1.get("cli_model")=="gpt-6.1-sol", "cli_model recorded")
log = open(os.environ["FAKE_LOG"]).read(); parts = log.split("=====CLAUDE")
c_r1 = next(x for x in parts if "round 1 (independent opinion)" in x)
ok("GPT 답변" not in c_r1 and "## 핵심 주장" in c_r1, "round1 independent, asks for key-claim list")
ok("No web access" in c_r1 and "--search" not in log, "web search off by default in discussion")
syn = next(x for x in parts if "moderator of a discussion" in x)  # 첫 질문(0번째)의 사회자 = Claude
ok("모델 A — round 1" in syn and "GPT — round" not in syn and "decide whether they substantially agree" in syn, "analysis is blind (모델 A/B)")
cn = its[3]; card = cn.get("card") or {}
ok(card.get("confidence")=="높음" and card["actions"][0]["work"] is True and card["decisions"][0]["recommend"]=="1024", f"conclusion card parsed {card}")
fin = cn["content"]; ok("모델 A" not in fin and ("GPT 의견이 더 타당" in fin or "Claude 의견이 더 타당" in fin) and "👉 다음에 할 일" in fin and "신뢰도: 높음" in fin, f"conclusion unblinded markdown {fin}")
ok("중립 정리(이름 가림) · Claude" in cn["cli_model"] and cn.get("agreement")=="agreed", "moderator recorded")
ddir = w.store.data_dir/cn["debate_dir"]
ok(sorted(f.name for f in ddir.iterdir())==sorted(["질문.md","1_GPT.md","1_Claude.md","결론.md"]), f"debate log files {list(ddir.iterdir())}")
ok(ddir.parent.name.endswith("첫 질문입니다 ComfyUI") and "GPT 의견이 더 타당" in (ddir/"결론.md").read_text(encoding="utf-8") or "Claude 의견이 더 타당" in (ddir/"결론.md").read_text(encoding="utf-8"), "debate folder named by conversation")
# 쟁점 있음 → 쟁점만 2라운드 → 결론 (사회자 교대: 두 번째 질문 = GPT)
cdx = post("/api/conversations")["id"]; post("/api/chat", {"question":"먼저","conversation_id":cdx,"target":"gpt"}, raw=True)
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"DISPUTE 해상도 어떻게?","conversation_id":cdx,"target":"both"}, raw=True)
types = [e["type"] for e in ev]; its = get("/api/conversation?id="+cdx)["items"]
ok(types.count("answer")==6, f"disputed: r1 x2 + 쟁점 + r2 x2 + 결론 {types}")
mod = next(i for i in its if i["model"]=="Moderator"); ok(mod["round"]==7 and len(mod["disputes"])==2 and "1. 해상도" in mod["content"] and "모델 A" not in mod["content"], f"disputes item {mod}")
r2 = [i for i in its if i.get("round")==2]; ok(len(r2)==2, "round 2 = disputed points only")
log = open(os.environ["FAKE_LOG"]).read()
ok("round 2 (disputed points only)" in log and "1. 해상도" in log and "round 3" not in log, "round 2 prompt lists disputes; resolved -> no round 3")
cn = its[-1]; ok(cn["model"]=="Council" and "GPT" in cn["cli_model"] and cn.get("agreement")=="disputed" and cn.get("rounds")==2, f"final by GPT moderator {cn.get('cli_model')}")
ok("MARK:FINAL_BLIND" in log, "final prompt (GPT moderator) blind with replies")
# 2라운드에서도 둘 다 유지 → 3라운드 1번만
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"DISPUTE KEEP 끝까지","conversation_id":cdx,"target":"both"}, raw=True)
types = [e["type"] for e in ev]; its = get("/api/conversation?id="+cdx)["items"]; log = open(os.environ["FAKE_LOG"]).read()
ok(types.count("answer")==8 and log.count("round 3 (final, unresolved points only)")==1 and its[-1].get("rounds")==3, f"unresolved -> round 3 once {types.count('answer')}")
r3 = next(x for x in log.split("=====CLAUDE") if "round 3 (final" in x); ok("1. 해상도" in r3 and "2. 노드 순서" not in r3.split("Unresolved points")[1].split("###")[1], "round 3 only unresolved points")
# 사회자가 형식을 지키지 않으면 받은 글을 결론으로
ev = post("/api/chat", {"question":"BADJSON 질문","conversation_id":cdx,"target":"both"}, raw=True)
cn = get("/api/conversation?id="+cdx)["items"][-1]; ok(cn["model"]=="Council" and not cn.get("card") and "형식 없음" in cn["content"], "unparseable moderator output kept as text")
# ✍️ 작성 요청: 초안 → 검토 (2회), 방향이 갈리면 → 답변 → 사회자
cw2 = post("/api/conversations")["id"]; open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"Flux 이미지 프롬프트 써줘","conversation_id":cw2,"target":"both"}, raw=True)
types = [e["type"] for e in ev]; its = get("/api/conversation?id="+cw2)["items"]; log = open(os.environ["FAKE_LOG"]).read()
ok(types.count("answer")==3 and "round 1 (independent" not in log and "moderator of a discussion" not in log, f"write: draft + review only {types}")
cn = its[-1]; ok(cn["model"]=="Council" and cn["card"]["deliverable"]=="다듬은 최종본" and cn["card"]["agreed"]==["문장 정리"] and cn.get("flow")=="write", f"write conclusion {cn.get('card')}")
ok([i.get("flow") for i in its[1:3]]==["write","write"] and its[1]["model"]=="GPT" and its[2]["model"]=="Claude", "drafter GPT, reviewer Claude (first turn)")
ev = post("/api/chat", {"question":"MAJOR 공지 문구 작성해줘","conversation_id":cw2,"target":"both"}, raw=True)
types = [e["type"] for e in ev]; its = get("/api/conversation?id="+cw2)["items"]
ok(types.count("answer")==4 and its[-1]["card"]["deliverable"]=="최종 결과물 본문" and its[-2].get("round")==6, f"write major -> reply + moderator {types}")
ok(debate_cls("A랑 B 중 어느 게 나아?")=="discuss" and debate_cls("이 문장 영어로 번역해줘")=="write" and debate_cls("ComfyUI 메모리 오류 원인")=="discuss", "classify write vs discuss")
# chat claude only — check shared context contains GPT label
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"두번째","conversation_id":c1,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("[GPT]\nGPT 답변" in log and "You are Claude" in log and "[Council 최종 결론]" in log, "claude sees GPT history with labels")
# gpt failure in both mode -> claude still answers, no council
ev = post("/api/chat", {"question":"FAILGPT 테스트","conversation_id":c1,"target":"both"}, raw=True)
types=[e["type"] for e in ev]; ok("model_error" in types and types.count("answer")==1 and types[-1]=="done", f"partial failure {types}")
ok(get("/api/conversation?id="+c1)["items"][-1]["role"]=="error", "partial failure persisted")
# busy conflict
w._busy.add(c1); r = post("/api/conversation/delete", {"id":c1}); ok(r[0]==409, "busy delete blocked"); w._busy.discard(c1)
# rename / archive
ok(post("/api/conversation/rename", {"id":c1,"title":"  워크플로우   분석 "})["meta"]["title"]=="워크플로우 분석", "rename")
ok(post("/api/conversation/archive", {"id":c1,"archived":True})["meta"]["archived"], "archive")
ok(post("/api/conversation/archive", {"id":c1,"archived":False})["meta"]["archived"] is False, "unarchive")
# rename then new message keeps user title
post("/api/chat", {"question":"세번째","conversation_id":c1,"target":"gpt"}, raw=True)
ok(get("/api/conversation?id="+c1)["meta"]["title"]=="워크플로우 분석", "user title kept")
# search
r = get("/api/search?q="+urllib.parse.quote("comfyui")); ok(len(r["items"])>=1 and r["items"][0]["conversation_id"]==c1 and "ComfyUI" in r["items"][0]["snippet"], "search case-insensitive")
ok(get("/api/search?q=")["items"]==[], "empty search returns nothing")
ok(get("/api/search?q="+urllib.parse.quote("워크플로우"))["items"][0]["kind"] in ("title","message"), "title search")
# export twice -> collision
e1 = post("/api/export", {"id":c1}); e2 = post("/api/export", {"id":c1})
ok(e1["filename"]!=e2["filename"] and e2["filename"].endswith("_2.md"), f"export collision {e1['filename']} {e2['filename']}")
md = pathlib.Path(e1["path"]).read_text(encoding="utf-8"); ok("# 워크플로우 분석" in md and "### Council 최종 결론" in md and "### GPT · 1차 의견 · gpt-6.1-sol" in md and "### Claude · 1차 의견" in md and "한글" in md, "markdown content")
from council_store import safe_filename
ok(safe_filename('a<b>:c"/d\\e|f?g*') == "a_b__c__d_e_f_g_" and safe_filename("CON").startswith("_") and safe_filename("...") == "대화", "safe filename")
# delete -> trash -> restore -> delete -> purge
ok(post("/api/conversation/delete", {"id":c2})["ok"], "delete")
ok([x["id"] for x in get("/api/conversations?scope=trash")["items"]]==[c2] and c2 not in [x["id"] for x in get("/api/conversations")["items"]], "in trash")
ok(post("/api/conversation/restore", {"id":c2})["meta"]["id"]==c2, "restore")
post("/api/conversation/delete", {"id":c2}); r = post("/api/conversation/purge", {"id":c1}); ok(r[0]==400, "purge requires trash")
ok(post("/api/conversation/purge", {"id":c2})["ok"] and not get("/api/conversations?scope=trash")["items"], "purge")
# bad ids
ok(post("/api/conversation/rename", {"id":"../x","title":"a"})[0]==400, "bad id rejected")
# ---- summarization ----
c3 = post("/api/conversations")["id"]
st = w.store
big = "가" * 13000
for k in range(14): st.append_message(c3, "user" if k%2==0 else "assistant", f"메시지{k} "+big, "사용자" if k%2==0 else "GPT")
before = pathlib.Path(st._paths(c3)[0]).read_bytes()
os.environ["FAIL_SUMMARY"]="1"
ev = post("/api/chat", {"question":"요약 실패 테스트","conversation_id":c3,"target":"claude"}, raw=True)
types=[e["type"] for e in ev]; ok("warning" in types and types.count("answer")==1, f"summary failure non-fatal {types}")
m = get("/api/conversation?id="+c3)["meta"]; ok(m["summary_error"] and m["summarized_through"]==0, "summary error recorded")
ok(pathlib.Path(st._paths(c3)[0]).read_bytes().startswith(before), "raw jsonl untouched")
saved = [e for e in ev if e["type"]=="saved"][0]["context"]; ok(saved["omitted"]>0, f"omitted counted {saved}")
del os.environ["FAIL_SUMMARY"]
ev = post("/api/chat", {"question":"요약 성공 테스트","conversation_id":c3,"target":"claude"}, raw=True)
types=[e["type"] for e in ev]; ok("summary" in types, f"summary updated {types}")
m = get("/api/conversation?id="+c3)["meta"]; ok(m["summary"].startswith("- 사용자") and m["summarized_through"]>0 and m["summary_model"]=="Claude" and not m["summary_error"], f"meta summary {m['summarized_through']}")
ctx, info = cc.build_context(st, c3)
ok("Long-term summary" in ctx and info["omitted"]==0, f"context uses summary {info}")
# message-unit: every recent block starts with a label and full content
rec = ctx.split("## Recent conversation (verbatim, oldest first)\n")[1]
ok(all(b.startswith("[") for b in rec.split("\n\n")), "no mid-message cut")
items = st.load_messages(c3)
ok(rec.split("\n\n") == [cc.message_block(i) for i in items[info["recent_from"]:]], "recent blocks are whole messages")
# below threshold -> skipped
ok(cc.maybe_summarize(st, c3)["status"]=="skipped", "no resummarize below threshold")
# huge single message truncated with marker
c4 = post("/api/conversations")["id"]; st.append_message(c4,"user","나"*200000,"사용자")
ctx,info = cc.build_context(st,c4); ok("앞부분" in ctx and len(ctx) < cc.RECENT_BUDGET_CHARS + 2000, "single huge message trimmed with marker")
# clear -> backup
r = post("/api/history/clear", {"id":c3}); ok(pathlib.Path(r["backup"]).exists() and get("/api/conversation?id="+c3)["items"]==[], "clear with backup")
# legacy jsonl without meta
lid = "1fa3f735-e3c8-4abb-8d11-9d17eef579d8"
(tmp/"data"/"conversations"/f"{lid}.jsonl").write_text(json.dumps({"role":"user","content":"옛날 질문","model":"사용자","time":1.0},ensure_ascii=False)+"\n",encoding="utf-8")
ok(any(x["id"]==lid and x["title"]=="옛날 질문" for x in get("/api/conversations")["items"]), "legacy V0.5 file listed")
ok(get("/api/history?conversation_id="+lid)["items"][0]["content"]=="옛날 질문", "compat history endpoint")

# ---- all models fail -> error record, excluded from next context ----
c5 = post("/api/conversations")["id"]
ev = post("/api/chat", {"question":"UNSUPPORTED 질문","conversation_id":c5,"target":"gpt","gpt_model":"gpt-6.1-sol"}, raw=True)
err = [e for e in ev if e["type"]=="error"][0]["text"]
ok("계정 기본값" in err and "Reading prompt" not in err and "ERROR" in err, "friendly hint + trimmed stderr")
its = get("/api/conversation?id="+c5)["items"]; ok([i["role"] for i in its]==["user","error"], "error record saved")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"다시 질문","conversation_id":c5,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read(); ok("UNSUPPORTED" not in log and "다시 질문" in log, "failed question excluded from context")
ok(not any(r["speaker"]=="오류" for r in get("/api/search?q="+urllib.parse.quote("모든 모델"))["items"]), "error not searchable")
ok("### 오류 기록" in w.store.to_markdown(c5), "export labels error")

# ---- modes ----
import tempfile as _tf
c6 = post("/api/conversations")["id"]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"대화 모드","conversation_id":c6,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("'--tools', ''" in log and "'--mcp-config'" in log and "'--strict-mcp-config'" in log and "mcp__council" in log
   and "--system-prompt" in log and "ai-council-chat" in log and "Council chat history tools" in log, "chat mode: no built-in tools, only the read-only Council history MCP, empty cwd")
_cfg = json.loads(next((pathlib.Path(w.chat_dir()) if hasattr(w, "chat_dir") else pathlib.Path(__import__("council_core").chat_dir())).glob(f"council_history_{c6}.json")).read_text(encoding="utf-8"))
ok(_cfg["mcpServers"]["council"]["args"][0].endswith("council_history_mcp.py") and c6 in _cfg["mcpServers"]["council"]["args"], "history MCP config per chat")
post("/api/conversation/crossref", {"conversation_id":c6, "on":False})
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"대화 모드 참고 끔","conversation_id":c6,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("'--disallowedTools', '*'" in log and "--mcp-config" not in log, "cross-ref off: pure chat, no history tools")
post("/api/conversation/crossref", {"conversation_id":c6, "on":True})
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"GPT 기록 도구","conversation_id":post("/api/conversations")["id"],"target":"gpt"}, raw=True)
_cl = [l for l in open(os.environ["FAKE_LOG"]).read().splitlines() if l.startswith("=====CODEX")]
ok(_cl and "mcp_servers.council.command=" in _cl[-1] and "default_tools_approval_mode='approve'" in _cl[-1] and _cl[-1].index("mcp_servers.council") < _cl[-1].index("'exec'"),
   "codex gets the history MCP server via -c before exec")
r = post("/api/chat", {"question":"작업","conversation_id":c6,"target":"claude","mode":"work"}); ok(r[0]==400, "work mode requires folder")
r = post("/api/chat", {"question":"작업","conversation_id":c6,"target":"claude","mode":"work","workdir":"/nope/x"}); ok(r[0]==400, "work mode bad folder")
wd = _tf.mkdtemp(dir=str(tmp)); open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"작업 질문","conversation_id":c6,"target":"claude","mode":"work","workdir":wd}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("'--tools', 'Read,Glob,Grep,Edit,Write,Bash'" in log and "CWD="+os.path.realpath(wd) in log and "Work mode" in log
   and "acceptEdits" in log and "Bash(mkdir:*)" in log and "bypassPermissions" not in log, "work mode: read/write/command tools, allowlist, cwd=workdir")
its = get("/api/conversation?id="+c6)["items"]; ok(its[-2].get("mode")=="work" and its[-2].get("workdir"), "mode saved on message")
# 📁＋ 추가 폴더: --add-dir (Claude·Codex), 프롬프트 안내, 기록 저장, 작업 폴더와 같은 폴더·중복은 제외
ex1 = _tf.mkdtemp(dir=str(tmp)); ex2 = _tf.mkdtemp(dir=str(tmp))
r = post("/api/chat", {"question":"작업","conversation_id":c6,"target":"claude","mode":"work","workdir":wd,"extra_dirs":["/nope/extra"]}); ok(r[0]==400, "extra folder must exist")
r = post("/api/chat", {"question":"작업","conversation_id":c6,"target":"claude","mode":"work","workdir":wd,"extra_dirs":[ex1]*11}); ok(r[0]==400, "extra folders limited to 10")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"추가 폴더 작업","conversation_id":c6,"target":"claude","mode":"work","workdir":wd,"extra_dirs":[ex1, ex2, ex1, wd]}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok(log.count("'--add-dir'")==2 and os.path.realpath(ex1) in log and os.path.realpath(ex2) in log and "Additional folders" in log
   and "CWD="+os.path.realpath(wd) in log, "extra folders: claude --add-dir x2 (dedupe, workdir skipped), cwd stays workdir")
its = get("/api/conversation?id="+c6)["items"]; ok(its[-2].get("extra_dirs")==[os.path.realpath(ex1), os.path.realpath(ex2)], "extra folders saved on message")
open(os.environ["FAKE_LOG"],"w").close()
cx = post("/api/conversations")["id"]
post("/api/chat", {"question":"추가 폴더 GPT 작업","conversation_id":cx,"target":"gpt","mode":"work","workdir":wd,"extra_dirs":ex1+"; "+ex2}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok(sum(l.count("'--add-dir'") for l in log.splitlines() if l.startswith("=====CODEX"))==2 and "workspace-write" in log, "extra folders: codex --add-dir in work mode (string with ;)")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"대화","conversation_id":cx,"target":"claude","extra_dirs":[ex1]}, raw=True)
ok("--add-dir" not in open(os.environ["FAKE_LOG"]).read(), "extra folders ignored outside work mode")
os.environ["FAKE_OLD"]="1"
ev = post("/api/chat", {"question":"구버전","conversation_id":c6,"target":"claude"}, raw=True)
ok([e["type"] for e in ev].count("answer")==1, "fallback when CLI lacks flags"); del os.environ["FAKE_OLD"]
shutil.rmtree(wd)
v = get("/api/versions?refresh=1"); ok(v["codex"]["installed"]=="0.154.0" and "update_command" in v["codex"], "versions endpoint")
c7 = post("/api/conversations")["id"]
post("/api/chat", {"question":"모델?","conversation_id":c7,"target":"gpt"}, raw=True)
ok(get("/api/conversation?id="+c7)["items"][-1]["cli_model"]=="gpt-6.1-sol", "actual codex model recorded for account default")
post("/api/chat", {"question":"모델2","conversation_id":c7,"target":"gpt","gpt_model":"gpt-6-sol"}, raw=True)
ok(get("/api/conversation?id="+c7)["items"][-1]["cli_model"]=="gpt-6-sol", "explicit model recorded")

# ---- attachments ----
wf = open(HERE/"fixtures"/"sample_workflow.json", encoding="utf-8").read()
c8 = post("/api/conversations")["id"]
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"이 워크플로우 분석해줘","conversation_id":c8,"target":"both","attachments":[{"name":"[GenVideo] _ test_v01.json","content":wf}]}, raw=True)
types=[e["type"] for e in ev]; ok(types.count("answer")==3, f"attach discussion {types}")
log = open(os.environ["FAKE_LOG"]).read()
ok("Parsed summary" in log and "### MUST (2개)" in log and "wan2.1_vace_14B_fp16.safetensors" in log and "Attached file summaries" in log, "attachment summary sent to models")
it = get("/api/conversation?id="+c8)["items"][0]
ok(it["attachments"][0]["kind"]=="workflow" and "MUST" in it["attachments"][0]["summary"] and "content" not in it["attachments"][0], "attachment recorded without raw")
ok(pathlib.Path(it["attachments"][0]["path"]).read_text(encoding="utf-8")==wf, "raw attachment saved in data/attachments")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"아까 그 워크플로우의 MUST 노드는?","conversation_id":c8,"target":"claude"}, raw=True)
ok("[첨부 요약: [GenVideo] _ test_v01.json]" in open(os.environ["FAKE_LOG"]).read(), "follow-up sees attachment summary")
ev = post("/api/chat", {"question":"","conversation_id":c8,"target":"gpt","attachments":[{"name":"note.txt","content":"메모"}]}, raw=True)
ok(get("/api/conversation?id="+c8)["items"][-2]["content"]=="첨부한 파일을 분석해줘.", "attachment-only question")
ok(post("/api/chat", {"question":"x","conversation_id":c8,"attachments":[{"name":"a.png","content":"x"}]})[0]==400, "reject non-text ext")
ok(post("/api/chat", {"question":"x","conversation_id":c8,"attachments":[{"name":f"{i}.txt","content":"x"} for i in range(6)]})[0]==400, "reject too many files")
ok(len(get("/api/search?q="+urllib.parse.quote("test_v01"))["items"])>=1, "search finds attachment name")
ok("📎 첨부: `[GenVideo] _ test_v01.json`" in w.store.to_markdown(c8), "export lists attachment")
adir = w.store.data_dir/"attachments"/c8
post("/api/conversation/delete", {"id":c8}); ok(adir.exists(), "trash keeps attachments")
post("/api/conversation/purge", {"id":c8}); ok(not adir.exists(), "purge removes attachments")

# ---- stop ----
import threading as _th, time as _t
c9 = post("/api/conversations")["id"]
res = {}
def _run(q, target, key): res[key] = post("/api/chat", {"question":q,"conversation_id":c9,"target":target}, raw=True)
th = _th.Thread(target=_run, args=("SLOWALL 질문","both","a")); t0=_t.time(); th.start(); _t.sleep(1.5)
ok(post("/api/chat/stop", {"conversation_id":c9, "reason":"esc"})["ok"], "stop accepted")
th.join(15); el=_t.time()-t0
types=[e["type"] for e in res["a"]]; ok("stopped" in types and types[-1]=="done" and el < 10, f"stopped quickly {el:.1f}s {types}")
its = get("/api/conversation?id="+c9)["items"]; ok(its[-1]["role"]=="error" and its[-1].get("failed_message_id")==its[-2]["id"], "stop recorded, question excluded")
ok("방법: Esc 키" in its[-1]["content"] and "중지 시점: 1라운드" in its[-1]["content"] and "경과 0분" in its[-1]["content"], f"stop detail recorded {its[-1]['content']}")
th = _th.Thread(target=_run, args=("SLOWCLAUDE 질문","both","b")); th.start(); _t.sleep(2.0)
post("/api/chat/stop", {"conversation_id":c9}); th.join(15)
types=[e["type"] for e in res["b"]]; ok(types.count("answer")==1 and "stopped" in types, f"partial kept {types}")
its = get("/api/conversation?id="+c9)["items"]; ok(its[-2]["model"]=="GPT" and its[-1]["role"]=="error" and not its[-1].get("failed_message_id"), "GPT answer kept after stop")
ok(post("/api/chat/stop", {"conversation_id":c9})["ok"] is False, "stop when idle is harmless")

# ---- images / videos ----
import subprocess as _sp
media_dir = tmp/"media"; media_dir.mkdir()
_sp.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc=size=320x240:rate=25","-frames:v","1",str(media_dir/"shot.png")], check=True)
_sp.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc=size=640x360:rate=25","-t","3","-pix_fmt","yuv420p",str(media_dir/"clip.mp4")], check=True)
def upload(conv, path, name=None):
    data = pathlib.Path(path).read_bytes()
    r = urllib.request.Request(B+f"/api/upload?conversation_id={conv}&name="+urllib.parse.quote(name or pathlib.Path(path).name), data=data, headers={"Content-Type":"application/octet-stream"})
    try: return json.loads(urllib.request.urlopen(r).read())
    except urllib.error.HTTPError as e: return e.code, json.loads(e.read())
# 🧩 첨부 이미지·영상 속 생성 정보(ComfyUI 워크플로우)를 경로 없이 자동으로 읽음 (V0.30.1, 데스크톱 앱처럼)
import struct as _st, zlib as _zl
def _chunk(t, d): return _st.pack(">I", len(d)) + t + d + _st.pack(">I", _zl.crc32(t + d) & 0xffffffff)
_wf = {"nodes":[{"id":145,"type":"LoadImage","title":"underpaint 소스","widgets_values":["under.png","image"]},
                {"id":7,"type":"KSampler","widgets_values":[42,"fixed",20,7,"euler","normal",1]}],
       "links":[[1,145,0,7,3,"IMAGE"]]}
_pr = {"7":{"class_type":"KSampler","inputs":{"seed":42}}}
_png = (pathlib.Path(media_dir/"shot.png").read_bytes()[:-12] + _chunk(b"zTXt", b"prompt\x00\x00" + _zl.compress(json.dumps(_pr).encode()))
        + _chunk(b"iTXt", b"workflow\x00\x00\x00\x00\x00" + json.dumps(_wf, ensure_ascii=False).encode()) + _chunk(b"IEND", b""))
(media_dir/"F_00044_.png").write_bytes(_png)
import council_media as _cm
mt = _cm.embedded_metadata(media_dir/"F_00044_.png", "image")
ok(json.loads(mt["workflow"])["nodes"][0]["id"]==145 and json.loads(mt["prompt"])["7"]["class_type"]=="KSampler", "PNG text chunks (iTXt/zTXt) read")
(media_dir/"wf.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBPEXIFxxxxMM\x00*workflow:" + json.dumps(_wf).encode() + b"\x00prompt:" + json.dumps(_pr).encode() + b"\x00")
mt = _cm.embedded_metadata(media_dir/"wf.webp", "image")
ok("workflow" in mt and json.loads(mt["prompt"])["7"]["inputs"]["seed"]==42, "WebP EXIF workflow/prompt read")
_sp.run(["ffmpeg","-v","error","-i",str(media_dir/"clip.mp4"),"-c","copy","-metadata","comment="+json.dumps({"prompt":_pr,"workflow":_wf}),str(media_dir/"vhs.mp4")], check=True)
mt = _cm.embedded_metadata(media_dir/"vhs.mp4", "video")
ok(json.loads(mt["workflow"])["nodes"][0]["type"]=="LoadImage" and "prompt" in mt, f"video comment workflow read {list(mt)}")
ok(_cm.embedded_metadata(media_dir/"shot.png", "image") == {}, "plain PNG: no metadata")
cwf = post("/api/conversations")["id"]
pi = upload(cwf, media_dir/"F_00044_.png")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"#145 underpaint 소스가 어디 연결됐는지 봐줘","conversation_id":cwf,"target":"claude","attachments":[{"name":"F_00044_.png","upload":pi["id"]}]}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("contains its ComfyUI workflow" in log and "underpaint 소스" in log and "LoadImage" in log and "Executed values (API 'prompt' metadata)" in log,
   "attached ComfyUI PNG: workflow summary + raw JSON go to the model without a path")
att = get("/api/conversation?id="+cwf)["items"][0]["attachments"][0]
ok("ComfyUI 워크플로우가 들어 있는 이미지" in att["summary"] and pathlib.Path(att["workflow_file"]).is_file(), "history keeps workflow summary + saved .workflow.json")
vi = upload(cwf, media_dir/"vhs.mp4")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"이 영상 워크플로우 봐줘","conversation_id":cwf,"target":"claude","attachments":[{"name":"vhs.mp4","upload":vi["id"]}]}, raw=True)
ok("contains its ComfyUI workflow" in open(os.environ["FAKE_LOG"]).read(), "attached video: embedded workflow read too")
c10 = post("/api/conversations")["id"]
img = upload(c10, media_dir/"shot.png", "캡처 화면.png"); ok(img.get("kind")=="image" and img["id"].endswith("캡처 화면.png"), f"image upload {img}")
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"이 이미지 설명해줘","conversation_id":c10,"target":"both","attachments":[{"name":"캡처 화면.png","upload":img["id"]}]}, raw=True)
types=[e["type"] for e in ev]; ok(types.count("answer")==3, f"image discussion {types}")
log = open(os.environ["FAKE_LOG"]).read()
ok("'--image'" in log and img["id"] in log, "codex got --image")
ok("'--tools', 'Read'" in log and "Image files to open with the Read tool" in log and ("CWD="+os.path.realpath(str(w.store.data_dir/"attachments"/c10))) in log, "claude reads image in attachment folder only")
it = get("/api/conversation?id="+c10)["items"][0]; att = it["attachments"][0]
ok(att["kind"]=="image" and att["images"] and "320×240" in att["summary"], f"image recorded {att['summary']}")
vid = upload(c10, media_dir/"clip.mp4")
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"영상 분석해줘","conversation_id":c10,"target":"gpt","attachments":[{"name":"clip.mp4","upload":vid["id"]}]}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
att = get("/api/conversation?id="+c10)["items"][-2]["attachments"][0]
ok(att["kind"]=="video" and len(att["frames"])==12 and "640×360" in att["summary"] and "25.0 fps" in att["summary"], f"video frames {len(att.get('frames',[]))}")
ok(log.count("'--image'")==12, f"12 frames sent to codex ({log.count(chr(39)+'--image'+chr(39))})")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"방금 영상 3번째 프레임은?","conversation_id":c10,"target":"gpt"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read(); ok(log.count("'--image'")==12, "follow-up re-sends latest media")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"다른 얘기인데 파이썬 최신 버전은?","conversation_id":c10,"target":"gpt"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read(); ok("'--image'" not in log, "unrelated later question does not re-send images (token saving)")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"아까 영상 마지막 장면 색감은?","conversation_id":c10,"target":"gpt"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read(); ok(log.count("'--image'")==12, "later question about the video re-sends frames")
rel = pathlib.Path(att["frames"][0]["path"]).relative_to(w.store.data_dir/"attachments"/c10).as_posix()
ok(urllib.request.urlopen(B+f"/api/attachment?conversation_id={c10}&file="+urllib.parse.quote(rel)).headers["Content-Type"]=="image/jpeg", "frame served")
try: urllib.request.urlopen(B+f"/api/attachment?conversation_id={c10}&file="+urllib.parse.quote("../../conversations/x")); ok(False, "traversal")
except urllib.error.HTTPError as e: ok(e.code==404, "path traversal blocked")
r = upload(c10, media_dir/"shot.png", "evil.exe"); ok(isinstance(r, tuple) and r[0]==400, "reject non-media upload")
r = post("/api/chat", {"question":"x","conversation_id":c10,"attachments":[{"name":"a","upload":"../x.png"}]}); ok(r[0]==400, "reject bad upload id")
# ---- ZIP ----
import zipfile as _zf, council_archive as _ca
zpath = media_dir/"project.zip"
with _zf.ZipFile(zpath, "w", _zf.ZIP_DEFLATED) as z:
    z.writestr("proj/README.md", "# 프로젝트 설명 ZIPREADME")
    z.writestr("proj/src/main.py", "print('ZIPMAIN')")
    z.writestr("proj/data/blob.bin", b"\x00\x01binary")
    z.write(media_dir/"shot.png", "proj/assets/shot.png")
    z.writestr("__MACOSX/proj/._main.py", "junk")
    z.writestr("proj/.DS_Store", "junk")
    z.writestr("../escape.txt", "ESCAPED")
    z.writestr("proj/node_modules/x/index.js", "NODEMOD")
    link = _zf.ZipInfo("proj/link"); link.external_attr = (0o120777 << 16); z.writestr(link, "/etc/passwd")
zup = upload(c10, zpath, "내 프로젝트.zip"); ok(zup.get("kind")=="zip", f"zip upload {zup}")
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"압축 파일 분석해줘","conversation_id":c10,"target":"claude","attachments":[{"name":"내 프로젝트.zip","upload":zup["id"]}]}, raw=True)
types=[e["type"] for e in ev]; log = open(os.environ["FAKE_LOG"]).read()
ok(types.count("answer")==1 and "ZIP 파일을 푸는 중" in json.dumps(ev, ensure_ascii=False), f"zip chat {types}")
ok("ZIPREADME" in log and "ZIPMAIN" in log and "proj/src/main.py" in log and "ZIP archive" in log, "zip text contents and file list sent to model")
ok("ESCAPED" not in log and "NODEMOD" not in log and "junk" not in log, "zip junk / escaping entries not sent")
ok("Image files to open with the Read tool" in log and "shot.png" in log, "zip images passed as images")
zatt = get("/api/conversation?id="+c10)["items"][-2]["attachments"][0]
zdir = pathlib.Path(zatt["folder"])
ok(zatt["kind"]=="zip" and zatt["count"]==4 and (zdir/"proj"/"src"/"main.py").is_file(), f"zip recorded {zatt.get('count')}")
ok(not (zdir.parent/"escape.txt").exists() and not (zdir/"escape.txt").exists() and not (zdir/"proj"/"link").exists() and not (zdir/"__MACOSX").exists(), "zip slip / symlink / __MACOSX blocked")
ok("폴더 밖을 가리키는 경로 1개" in zatt["summary"] and "바로가기(링크) 1개" in zatt["summary"], "skipped entries listed")
_info = _zf.ZipInfo("x"); _info.filename = "한글 폴더/파일.txt".encode("cp949").decode("cp437"); _info.flag_bits = 0
ok(_ca._entry_name(_info) == "한글 폴더/파일.txt", "cp949 zip names decoded")
open(os.environ["FAKE_LOG"],"w").close()
bad = media_dir/"broken.zip"; bad.write_bytes(b"not a zip at all")
bup = upload(c10, bad)
ev = post("/api/chat", {"question":"풀어줘","conversation_id":c10,"target":"claude","attachments":[{"name":"broken.zip","upload":bup["id"]}]}, raw=True)
types=[e["type"] for e in ev]
ok("error" in types and types.count("answer")==0 and open(os.environ["FAKE_LOG"]).read()=="", f"broken zip: no model call {types}")
ok(get("/api/conversation?id="+c10)["items"][-1]["content"].startswith("ZIP 파일을 풀지 못해"), "broken zip error recorded")
open(os.environ["FAKE_LOG"],"w").close()
wdz = pathlib.Path(tempfile.mkdtemp(dir=str(tmp)))
post("/api/chat", {"question":"이 ZIP 내용을 작업 폴더에 정리해줘","conversation_id":c10,"target":"claude","mode":"work","workdir":str(wdz),"attachments":[{"name":"내 프로젝트.zip","upload":zup["id"]}]}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("'--add-dir'" in log and str(w.store.data_dir/"attachments"/c10) in log, "work mode can read extracted zip folder")

# ---- ffmpeg 없음 ----
import council_media as _cm
_orig = _cm.find_tool; _cm.find_tool = lambda n: ""
ok(get("/api/status")["ffmpeg"] is False, "status reports missing ffmpeg")
r = upload(c10, media_dir/"clip.mp4"); ok(isinstance(r, tuple) and r[0]==400 and "ffmpeg" in r[1]["error"], "video upload refused without ffmpeg")
ok(upload(c10, media_dir/"shot.png").get("kind")=="image", "images still work without ffmpeg")
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"영상 분석","conversation_id":c10,"target":"both","attachments":[{"name":"clip.mp4","upload":vid["id"]}]}, raw=True)
types=[e["type"] for e in ev]; log=open(os.environ["FAKE_LOG"]).read()
ok("error" in types and types.count("answer")==0 and log=="", f"no model call when frames fail {types}")
its=get("/api/conversation?id="+c10)["items"]; ok(its[-1]["role"]=="error" and its[-1].get("failed_message_id")==its[-2]["id"], "failure recorded, question excluded")
_cm.find_tool = _orig
ok(get("/api/status")["ffmpeg"] is True, "status reports ffmpeg")
# 대화 목록 아이콘: 사용 모델·모드
L = {x["id"]: x for x in get("/api/conversations?scope=all")["items"]}
ok(L[c1]["models"]==["claude","gpt"] and L[c1]["modes"]==["chat"], f"list tags both/chat {L[c1].get('models')} {L[c1].get('modes')}")
ok("work" in L[c6]["modes"] and L[c6]["models"]==["claude"], f"list tags work/claude {L[c6].get('models')} {L[c6].get('modes')}")
c11 = post("/api/conversations")["id"]
ok(get("/api/conversations")["items"][0]["models"]==[] , "new conversation has no model tag")
post("/api/chat", {"question":"FAILGPT 만","conversation_id":c11,"target":"gpt"}, raw=True)
ok({x["id"]: x for x in get("/api/conversations")["items"]}[c11]["models"]==["gpt"], "failed-only conversation shows asked model")
# 이전 버전 메타(태그 없음)도 원문에서 계산
mp = w.store.data_dir/"conversations"/f"{c1}.meta.json"; m = json.loads(mp.read_text(encoding="utf-8"))
for k in ("models_used","models_asked","modes_used"): m.pop(k, None)
mp.write_text(json.dumps(m), encoding="utf-8")
ok({x["id"]: x for x in get("/api/conversations")["items"]}[c1]["models"]==["claude","gpt"], "old meta backfilled")
# CLI 업데이트·로그인 버튼
open(os.environ["FAKE_LOG"],"w").close()
r = post("/api/cli/update", {"name":"codex"})
ok(r["ok"] and r["after"]=="0.154.0" and "'install', '-g', '@openai/codex@latest'" in open(os.environ["FAKE_LOG"]).read(), f"cli update codex {r}")
r = post("/api/cli/update", {"name":"claude"}); ok(r["ok"] and r["after"]=="2.1.290", f"cli update claude {r}")
os.environ["FAKE_NPM_FAIL"]="1"; r = post("/api/cli/update", {"name":"codex"}); del os.environ["FAKE_NPM_FAIL"]
ok(not r["ok"] and "사용 중" in r["hint"] and "EBUSY" in r["output"], "cli update failure hint")
ok(post("/api/cli/update", {"name":"rm"})[0]==400, "cli update rejects unknown name")
w._busy.add("x"); r = post("/api/cli/update", {"name":"codex"}); w._busy.discard("x"); ok(r[0]==409, "cli update blocked while answering")
w._cli_updating.add("codex"); r = post("/api/chat", {"question":"q","conversation_id":c1,"target":"gpt"}); w._cli_updating.discard("codex")
ok(r[0]==409 and "업데이트" in r[1]["error"], "chat blocked while updating")
r = post("/api/cli/login", {"name":"codex"}); ok(r["opened"] is False and "login" in r["command"], "login returns command off Windows")
_st = tmp/"data"/"cli_state.json"; _old = _st.read_text(encoding="utf-8") if _st.exists() else None
_st.write_text(json.dumps({"default_seen": {"gpt": {"model": "old-acct-model", "time": 1}, "claude": {"model": "keep", "time": 1}}, "usage": {}}), encoding="utf-8")
r = post("/api/cli/login", {"name":"codex", "switch": True})
ok(r["opened"] is False and r["switch"] is True and "logout" in r["command"] and r["command"].index("logout") < r["command"].rindex("login"), "switch account returns logout then login")
_sd = json.loads(_st.read_text(encoding="utf-8"))["default_seen"]
ok("gpt" not in _sd and _sd.get("claude", {}).get("model") == "keep", "switch account forgets only that CLI's remembered default model")
r = post("/api/cli/login", {"name":"claude", "switch": True}); ok("claude auth logout" in r["command"], "claude switch uses auth logout")
if _old is not None: _st.write_text(_old, encoding="utf-8")
# 계정 기본 모델 표시 · 사용 횟수
os.environ["CODEX_HOME"] = str(tmp/"nocodex"); os.environ["CLAUDE_CONFIG_DIR"] = str(tmp/"noclaude")
c12 = post("/api/conversations")["id"]
post("/api/chat", {"question":"기본 모델 확인","conversation_id":c12,"target":"both","gpt_model":"account default","claude_model":"account default"}, raw=True)
d = get("/api/conversation?id="+c12)["items"]
cr = next(i for i in d if i["model"]=="Claude" and i.get("round")==1)
ok(cr["content"]=="Claude 답변 ✓ 한글" and cr.get("cli_model")=="claude-opus-5-5", f"claude json parsed + real model {cr.get('cli_model')}")
s = get("/api/status")
ok(s["default_models"]["gpt"]=={"model":"gpt-6.1-sol","source":"seen"} and s["default_models"]["claude"]=={"model":"claude-opus-5-5","source":"seen"}, f"default models {s['default_models']}")
ok(s["usage"]["today"]["gpt"]>=1 and s["usage"]["today"]["claude"]>=2, f"usage counted {s['usage']}")
(tmp/"noclaude").mkdir(); (tmp/"noclaude"/"settings.json").write_text('{"model":"opus"}')
ok(get("/api/status")["default_models"]["claude"]=={"model":"opus","source":"config"}, "claude default from settings.json")
# 'Opus 최신' 별칭 → 실제로 답한 버전을 기억해 표시, CLI 업데이트·계정 변경이면 잊음
post("/api/chat", {"question":"최신 별칭","conversation_id":c12,"target":"claude","claude_model":"opus"}, raw=True)
ok(get("/api/status")["alias_models"].get("opus")=="claude-opus-5-6", f"alias → real model {get('/api/status')['alias_models']}")
_uc = w.council_versions.update_cli
w.council_versions.update_cli = lambda n: {"ok": True, "before": "1", "after": "1"}
post("/api/cli/update", {"name":"claude"}); ok(get("/api/status")["alias_models"], "same CLI version keeps the remembered model")
w.council_versions.update_cli = lambda n: {"ok": True, "before": "1", "after": "2"}
post("/api/cli/update", {"name":"claude"}); ok(get("/api/status")["alias_models"]=={}, "CLI updated → remembered model forgotten")
w.council_versions.update_cli = _uc
os.environ["FAKE_PLAIN"]="1"; post("/api/chat", {"question":"구버전 출력","conversation_id":c12,"target":"claude"}, raw=True); del os.environ["FAKE_PLAIN"]
ok(get("/api/conversation?id="+c12)["items"][-1]["content"]=="Claude 답변 ✓ 한글", "plain text output still works")
import council_core as core
try: core._claude_result('{"type":"result","is_error":true,"result":"Usage limit reached"}', {}); ok(False, "json error raises")
except core.CliFailure as e: ok("Usage limit" in e.stdout and "사용량" in e.hint(), "json error raises with hint")
# 웹 검색 옵션
c13 = post("/api/conversations")["id"]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"최신 정보 확인","conversation_id":c13,"target":"both","web":True}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("=====CODEX ['--search', '-c'" in log and "'--tools', 'WebSearch,WebFetch'" in log and "'--allowedTools', 'WebSearch,WebFetch,mcp__council'" in log, "web search flags passed")
its = get("/api/conversation?id="+c13)["items"]
ok(its[0].get("web") is True and all(i.get("web") for i in its if i.get("round")), "web flag recorded")
ok("## Web search" in log, "web note in prompt")
os.environ["FAKE_NO_SEARCH"]="1"; ev = post("/api/chat", {"question":"구버전 codex","conversation_id":c13,"target":"gpt","web":True}, raw=True); del os.environ["FAKE_NO_SEARCH"]
types=[e["type"] for e in ev]; ok("warning" in types and types.count("answer")==1 and not get("/api/conversation?id="+c13)["items"][-1].get("web"), f"old codex falls back without search {types}")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"단독","conversation_id":c13,"target":"claude"}, raw=True)
_l = open(os.environ["FAKE_LOG"]).read(); ok("WebSearch" not in _l and "'--tools', ''" in _l, "web off for single chat by default")
ok(post("/api/debate", {"question":"x"})[0]==410, "legacy debate api retired")
r = post("/api/debate/open", {"dir":"debates/../../etc"}); ok(r[0]==400, "debate open rejects outside path")
dd = next(i for i in get("/api/conversation?id="+c1)["items"] if i.get("debate_dir"))["debate_dir"]
ok(post("/api/debate/open", {"dir":dd})["opened"] is False, "debate open returns path off Windows")
# ---- MCP (승인 기반) ----
import time as _t2
t0=_t2.time(); st = post("/api/mcp/refresh", {}); el=_t2.time()-t0
ok(el < 15 and [t["name"] for t in st["tools"]]==["mcp__claude_ai_Higgsfield__balance","mcp__claude_ai_Higgsfield__generate_video"], f"mcp discovery stops after init ({el:.1f}s) {st}")
kinds = {t["tool"]: t["kind"] for t in st["tools"]}; ok(kinds=={"balance":"read","generate_video":"action"} and st["servers"][0]["name"]=="claude.ai Higgsfield", f"mcp tool kinds {kinds}")
ok(get("/api/mcp")["allowed"]==[], "nothing allowed by default")
c14 = post("/api/conversations")["id"]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"MCP 끄고 질문","conversation_id":c14,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read(); ok("--strict-mcp-config" in log and "bypassPermissions" not in log, "mcp off: strict mcp config")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"USE_MCP 영상 만들어줘","conversation_id":c14,"target":"claude","mcp":True}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("--strict-mcp-config" not in log and "bypassPermissions" not in log and "Connected tools (MCP)" in log, "mcp on: servers loaded, no bypass, rule in prompt")
it = get("/api/conversation?id="+c14)["items"][-1]
ok(it.get("mcp") and it.get("mcp_denials") and it["mcp_denials"][0]["tool"]=="mcp__claude_ai_Higgsfield__generate_video" and "고양이" in it["mcp_denials"][0]["input"], f"denied tool recorded {it.get('mcp_denials')}")
post("/api/chat", {"question":"USE_MCP 영상 만들어줘","conversation_id":c14,"target":"claude","mcp":True,"allow_once":["mcp__claude_ai_Higgsfield__generate_video","rm -rf"]}, raw=True)
its = get("/api/conversation?id="+c14)["items"]
ok(its[-1]["content"]=="MCP 실행 결과: 생성 완료" and not its[-1].get("mcp_denials") and its[-2].get("allow_once")==["mcp__claude_ai_Higgsfield__generate_video"], "allow once runs the tool, invalid names dropped")
ok(get("/api/mcp")["allowed"]==[], "allow once is not saved")
ok(post("/api/mcp/allow", {"tool":"mcp__claude_ai_Higgsfield__balance","allowed":True})["allowed"]==["mcp__claude_ai_Higgsfield__balance"], "always allow saved")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"잔액?","conversation_id":c14,"target":"claude","mcp":True}, raw=True)
ok("'--allowedTools', 'mcp__claude_ai_Higgsfield__balance,mcp__council'" in open(os.environ["FAKE_LOG"]).read(), "always-allowed tool passed")
ok(post("/api/mcp/allow", {"tool":"Bash","allowed":True})[0]==400, "only mcp tools can be allowed")
post("/api/mcp/allow", {"tool":"mcp__claude_ai_Higgsfield__balance","allowed":False}); ok(get("/api/mcp")["allowed"]==[], "allow revoked")
# Codex MCP: config.toml 에 직접 적힌 서버만 끈다 (설정 밖 서버를 끄면 'invalid transport' 로 시작 실패하던 문제)
os.environ["FAKE_CODEX_MCP"]='[{"name":"higgs","enabled":true},{"name":"plugin_srv","enabled":true}]'
(tmp/"nocodex").mkdir(exist_ok=True); (tmp/"nocodex"/"config.toml").write_text('model = "gpt-6.1-sol"\n[mcp_servers.higgs]\ncommand = "x"\n[mcp_servers."bad name"]\nurl = "y"\n', encoding="utf-8")
import council_core as _cc; _cc._codex_mcp_cache[:] = [0.0, []]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"gpt mcp","conversation_id":c14,"target":"gpt","mcp":True}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read()
ok("'-c', 'mcp_servers.higgs.enabled=false', '-c', \"mcp_servers.council.command=" in lg and "plugin_srv" not in lg and "bad name" not in lg, f"only config.toml servers disabled {lg[:300]}")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"gpt mcp on","conversation_id":c14,"target":"gpt","mcp_gpt":True}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read()
ok("enabled=false" not in lg and "CODEX" in lg, "GPT MCP on: Codex MCP servers stay enabled")
ok(get("/api/conversation?id="+c14)["items"][-1].get("mcp") is True, "GPT MCP use recorded")
os.environ["FAKE_CONFIG_ERR"]="1"; _cc._codex_mcp_cache[:] = [0.0, []]
ev = post("/api/chat", {"question":"config err","conversation_id":c14,"target":"gpt"}, raw=True); del os.environ["FAKE_CONFIG_ERR"]
ok(get("/api/conversation?id="+c14)["items"][-1]["role"]=="assistant", f"config error retries without mcp override {[e['type'] for e in ev]}")
(tmp/"nocodex"/"config.toml").unlink()
del os.environ["FAKE_CODEX_MCP"]
# Windows: 공백 있는 경로의 .cmd 실행 명령줄 (C:\Program Files\nodejs\npm.cmd)
import council_core as _c3
cl = _c3.win_cmdline(["C:\\Windows\\system32\\cmd.exe","/d","/s","/c","C:\\Program Files\\nodejs\\npm.cmd","install","-g","@openai/codex@latest"])
ok(cl == 'C:\\Windows\\system32\\cmd.exe /d /s /c ""C:\\Program Files\\nodejs\\npm.cmd" install -g @openai/codex@latest"', f"cmd /s quoting {cl}")
ok(_c3.win_cmdline(["/usr/bin/codex","exec"]) == ["/usr/bin/codex","exec"], "non-cmd commands unchanged")
ok(_c3.decode_output("'C:\\Program'은(는) 내부 또는 외부 명령".encode("cp949")).startswith("'C:\\Program'은(는)"), "cp949 error text decoded")
# macOS 실행 파일
import subprocess as _sp2, stat as _st
st = get("/api/status"); ok(st["platform"] in ("windows","mac","linux") and st["setup"], "status reports platform/setup")
for f in ("Setup-mac.command", "AI-Council.command", "Update-mac.command",
          "0_처음 설치 (Mac).command", "1_AI Council 실행 (Mac).command", "2_업데이트 (Mac).command"):
    fp = ROOT/f; ok(fp.exists() and fp.stat().st_mode & _st.S_IXUSR and b"\r\n" not in fp.read_bytes(), f"{f} exists, executable, LF")
    ok(_sp2.run(["bash","-n",str(fp)]).returncode == 0, f"{f} bash syntax")
# ---- 수정 모드 ----
import subprocess as _sp3
ed = tmp/"editrepo"; ed.mkdir()
c15 = post("/api/conversations")["id"]
post("/api/chat", {"question":"EDIT_FILE 고쳐줘","conversation_id":c15,"target":"claude","mode":"edit","workdir":str(ed)}, raw=True)
its = get("/api/conversation?id="+c15)["items"]
ok((ed/"claude_new.txt").exists() and its[-1]["role"]=="assistant" and its[-2].get("mode")=="work", "non-git folder: works without checkpoint, old 'edit' = work")
(ed/"claude_new.txt").unlink()
st = post("/api/edit/checkpoint", {"workdir":str(ed)}); ok(st["repo"] and st["clean"], f"checkpoint creates repo {st}")
(ed/"app.txt").write_text("원본\n", encoding="utf-8")
ok(post("/api/edit/status", {"workdir":str(ed)})["clean"] is False, "dirty folder detected (UI offers checkpoint)")
post("/api/edit/checkpoint", {"workdir":str(ed)})
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"EDIT_FILE 고쳐줘","conversation_id":c15,"target":"claude","mode":"edit","workdir":str(ed)}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("'--permission-mode', 'acceptEdits'" in log and "Edit,Write,Bash" in log, "claude work permissions: edit + commands, acceptEdits")
its = get("/api/conversation?id="+c15)["items"]; rec = its[-1]
ok(rec["role"]=="edit" and {f["path"]:f["status"] for f in rec["files"]}=={"claude_new.txt":"new","app.txt":"modified"} and "+Claude 수정" in rec["diff"], f"changes recorded {rec.get('files')}")
ok(post("/api/edit/apply", {"conversation_id":c15,"ref":rec["id"],"action":"revert"})["ok"], "revert ok")
ok(not (ed/"claude_new.txt").exists() and (ed/"app.txt").read_text(encoding="utf-8")=="원본\n", "revert restored files")
ok(post("/api/edit/apply", {"conversation_id":c15,"ref":rec["id"],"action":"commit"})[0]==409, "cannot apply twice")
post("/api/chat", {"question":"EDIT_FILE 다시","conversation_id":c15,"target":"claude","mode":"edit","workdir":str(ed)}, raw=True)
rec2 = get("/api/conversation?id="+c15)["items"][-1]
ok(post("/api/edit/apply", {"conversation_id":c15,"ref":rec2["id"],"action":"commit","message":"테스트 커밋"})["ok"], "commit ok")
logtxt = _sp3.run(["git","-C",str(ed),"log","--oneline"],capture_output=True,text=True).stdout
ok("테스트 커밋" in logtxt and (ed/"claude_new.txt").exists(), f"commit recorded {logtxt}")
# GPT 수정: workspace-write 샌드박스
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"EDIT_FILE gpt","conversation_id":c15,"target":"gpt","mode":"edit","workdir":str(ed)}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read()
ok("'--sandbox', 'workspace-write'" in lg and (ed/"gpt_new.txt").exists(), "codex work uses workspace-write")
ok("sandbox_workspace_write.network_access=true" in lg and "danger-full-access" not in lg and "dangerously" not in lg, "GPT work mode: internet allowed, still sandboxed")
recg = get("/api/conversation?id="+c15)["items"][-1]; post("/api/edit/apply", {"conversation_id":c15,"ref":recg["id"],"action":"revert"})
ok(not (ed/"gpt_new.txt").exists(), "gpt changes reverted")
# 토론 + 수정: 1·2라운드는 읽기 전용, 결론 뒤 Claude 한 모델만 구현
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"EDIT_FILE 토론 후 수정","conversation_id":c15,"target":"both","mode":"edit","workdir":str(ed)}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
items = get("/api/conversation?id="+c15)["items"]
rr = {i.get("round"): i["model"] for i in items[-8:] if i.get("round") in (3, 4, 5)}
r3i = next(i for i in reversed(items) if i.get("round")==3)
ok(rr == {3:"Claude"} and items[-1]["role"]=="edit", f"discussion+work: analysis -> agreement -> Claude runs once, no review after {rr}")
ok(log.count("acceptEdits")==1 and "workspace-write" not in log and "analysis round (read only" in log and "'read-only'" in log, "analysis rounds are read-only")
ok("WORK MODE: right after you" in log and "There is no separate review afterwards" in log and "will review your result" not in log, "moderator writes the full spec; executor verifies itself")
# 예전 대화의 검토 항목(round 4)에서 🔧 지적 반영하기는 그대로 동작
rv = w.store.append_message(c15, "assistant", "1. 문제: X 를 고쳐야 함", "GPT", round=4, mode="read", review_verdict="issues")
post("/api/edit/apply", {"conversation_id":c15,"ref":items[-1]["id"],"action":"revert"})
# 🔧 지적 반영하기: 구현했던 Claude 세션을 이어서 (--resume) 검토 내용만 전달
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"🔧 GPT 검토 지적 반영","conversation_id":c15,"target":"claude","mode":"work","workdir":str(ed),
                   "resume":r3i["claude_session"],"resume_reason":"review","review_ref":rv["id"]}, raw=True)
log = open(os.environ["FAKE_LOG"]).read(); items = get("/api/conversation?id="+c15)["items"]
fx = next(i for i in reversed(items) if i["role"]=="assistant"); uq = [i for i in items if i["role"]=="user"][-1]
ok("'--resume', '"+r3i["claude_session"]+"'" in log and "Apply the review" in log and rv["content"][:20] in log and "Newest user question" not in log,
   "apply review: same session, only the review is sent")
ok(fx.get("round")==5 and fx.get("review_ref")==rv["id"] and uq.get("review_ref")==rv["id"], "applied review recorded (round 5, linked)")
html_ = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("function processBox" in html_ and "function reviewBar" in html_ and "_final" in html_, "UI: process above, final result last, review bar")
# 실행 모델을 GPT 로: GPT 가 실행(workspace-write + 인터넷), Claude 가 검토(읽기 전용)
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"EDIT_FILE GPT 실행","conversation_id":c15,"target":"both","mode":"work","workdir":str(ed),"executor":"gpt"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read(); items = get("/api/conversation?id="+c15)["items"]
rr = {i.get("round"): i["model"] for i in items[-8:] if i.get("round") in (3, 4, 5)}
ok(rr.get(3)=="GPT" and 4 not in rr and log.count("workspace-write")>=1 and "acceptEdits" not in log, f"executor GPT runs once {rr}")
ok([i for i in items if i["role"]=="user"][-1].get("executor")=="gpt", "executor saved")
post("/api/edit/apply", {"conversation_id":c15,"ref":items[-1]["id"],"action":"revert"})
# 작업 모드 명령: 허용 목록에 없으면 막히고 승인 요청, 이번만/항상 허용
cw = tmp/"cmdwork"; cw.mkdir(); c16 = post("/api/conversations")["id"]
post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":c16,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
a = get("/api/conversation?id="+c16)["items"][-1]
ok(a.get("cmd_denials") and a["cmd_denials"][0]["prefixes"]==["npm install"] and not (cw/"cmd_ran.txt").exists(), f"blocked command -> approval card {a.get('cmd_denials')}")
ok(a.get("paused") and not (cw/"skipped_ahead.txt").exists() and a["elapsed"] < 3, f"blocked command stops right there (no skipping ahead) {a.get('elapsed')}")
ok(a.get("claude_session","").startswith("sess-") and "1단계를 실행합니다" in a["content"], "paused answer keeps session id and Claude's progress text")
# 승인 후 이어서: 같은 Claude 세션을 --resume 으로 (처음부터 다시 하지 않음)
sid = a.get("claude_session"); ok(bool(sid), "work answer keeps claude session id")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"↪ 승인한 명령으로 이어서 진행","conversation_id":c16,"target":"claude","mode":"work","workdir":str(cw),
                   "allow_cmds_once":["npm install"], "resume":sid, "approved_names":["npm install"], "blocked_cmds":["npm install express"]}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); last = get("/api/conversation?id="+c16)["items"][-1]
ok("'--resume', '"+sid+"'" in lg and "Run the blocked step again" in lg and "Newest user question" not in lg and "Bash(npm install:*)" in lg, "resume: same session, short prompt, approval applied")
ok(last.get("resumed") and (cw/"resumed.txt").read_text()==sid, "resumed answer recorded")
ok("The blocked command(s) were:\n- npm install express" in lg, "resume note names the blocked command")
cd2 = post("/api/conversations")["id"]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":cd2,"target":"both","mode":"work","workdir":str(cw),"executor":"claude"}, raw=True)
its = get("/api/conversation?id="+cd2)["items"]; rounds = [i.get("round") for i in its if i["role"]=="assistant"]
r3 = next((i for i in its if i.get("round")==3), {})
ok(r3.get("paused") and 4 not in rounds and 5 not in rounds and r3.get("claude_session"), f"discussion: paused executor waits for approval {rounds}")
html_ = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("const canResume" in html_ and "[3, 5].includes(item.round)" in html_, "approval in discussion+work resumes the executor session (no full rerun)")
# 시간 제한: 진행 중이면 기다리고(출력 없는 시간 기준), 상한을 넘으면 세션을 남긴 채 '이어서 진행'
_old_t = (w.ATTACH_TIMEOUT, w.WORK_TIMEOUT, w.WORK_HARD_LIMIT)
w.ATTACH_TIMEOUT, w.WORK_TIMEOUT, w.WORK_HARD_LIMIT = 3, 3, 60
ct2 = post("/api/conversations")["id"]
w.HEARTBEAT_SECONDS = 1
evhb = post("/api/chat", {"question":"PROGRESS_LOOP 작업","conversation_id":ct2,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
ok(sum(e["type"]=="ping" for e in evhb) >= 5, "heartbeat pings keep the stream alive during long work")
w.HEARTBEAT_SECONDS = 15
ok(get("/api/conversation?id="+ct2).get("busy") is False, "conversation reports busy=False when idle")
# 🔄 새로고침 뒤 이어 보기: 진행 중인 작업의 단계·최근 활동을 /api/live 로
import threading as _th
_t = _th.Thread(target=lambda: post("/api/chat", {"question":"PROGRESS_LOOP 이어 보기","conversation_id":ct2,"target":"claude","mode":"work","workdir":str(cw)}, raw=True))
_t.start(); _t2.sleep(4)
lv = get("/api/live?id="+ct2)
ok(lv["busy"] is True and lv["stage"] and len(lv["log"]) >= 1 and lv["log"][-1]["model"]=="Claude" and lv["started"] > 0, f"live progress while running {str(lv)[:200]}")
ok(next(x for x in get("/api/conversations")["items"] if x["id"]==ct2)["busy"] is True
   and not [x for x in get("/api/conversations")["items"] if x["busy"] and x["id"]!=ct2], "conversation list marks the running chat (sidebar spinner)")
# 💬 여러 대화 동시 진행: 다른 대화는 바로 보낼 수 있음 (같은 대화만 막힘)
_oc = post("/api/conversations")["id"]
ok(post("/api/chat", {"question":"동시에 다른 대화","conversation_id":_oc,"target":"claude"}, raw=True)[-1]["type"]=="done"
   and get("/api/live?id="+ct2)["busy"] is True, "another chat runs while the first is still working")
rp = (lv.get("report") or {}).get("item") or {}
ok(rp.get("kind") == "report" and rp.get("text","").startswith("📍 구현 끝") and lv["report"]["model"] == "Claude", f"📍 progress report kept for live view {lv.get('report')}")
_t.join(60)
_d = get("/api/conversation?id="+ct2)["items"][-1]
ok(any(a.get("kind") == "report" for a in _d.get("activity") or []), "report saved in activity log")
lv = get("/api/live?id="+ct2); ok(lv == {"busy": False}, f"live cleared when done {lv}")
a = get("/api/conversation?id="+ct2)["items"][-1]
ok(a["role"]=="assistant" and "오래 걸린 작업 완료" in a["content"] and a["elapsed"] > 10, f"progress keeps the run alive past the idle limit ({a.get('elapsed')}s)")
w.WORK_HARD_LIMIT = 5
post("/api/chat", {"question":"PROGRESS_LOOP 작업 2","conversation_id":ct2,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
a = get("/api/conversation?id="+ct2)["items"][-1]
ok(a.get("paused")=="timeout" and a.get("claude_session","").startswith("sess-") and a["elapsed"] < 12 and "진행" in a["content"], f"hard limit -> paused with session, not an error ({a.get('paused')}, {a.get('elapsed')}s)")
w.WORK_HARD_LIMIT = 60
# ⏱ 환경설정의 Work 시간 상한: 기본 60분, 0 = 제한 없음, 정해진 값만
ok(get("/api/settings")["work_limit_min"]==60, "work cap default 60 min")
ok(post("/api/settings", {"work_limit_min":0})["work_limit_min"]==0 and w.settings.work_limit()==0, "work cap can be turned off")
ok(post("/api/settings", {"work_limit_min":45})[0]==400, "work cap only from the list")
post("/api/settings", {"work_limit_min":60})
post("/api/chat", {"question":"SILENT_HANG 작업","conversation_id":ct2,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
a = get("/api/conversation?id="+ct2)["items"][-1]
ok(a.get("paused")=="timeout" and a["elapsed"] < 10, f"no output for the idle limit -> paused ({a.get('elapsed')}s)")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"↪ 시간 제한으로 멈춘 작업 이어서 진행","conversation_id":ct2,"target":"claude","mode":"work","workdir":str(cw),
                   "resume":a["claude_session"], "resume_reason":"timeout"}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); ok("'--resume'" in lg and "stopped by the time limit" in lg, "timeout resume uses the time-limit note")
w.ATTACH_TIMEOUT, w.WORK_TIMEOUT, w.WORK_HARD_LIMIT = _old_t
ct3 = post("/api/conversations")["id"]
ev = post("/api/chat", {"question":"HEREDOC_FAIL","conversation_id":ct3,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
ok(any(e["type"]=="progress" and e["item"]["kind"]=="error" and "syntax error" in e["item"]["text"] for e in ev), f"tool errors shown in the activity log {[e for e in ev if e['type'] in ('progress','error','model_error')][:4]}")
import council_core as _cx
ok(_cx._stream_texts('{"type":"assistant","message":{"content":[{"type":"text","text":"설명입니다"}]}}\n{"type":"user"}') == "설명입니다", "raw stream JSON reduced to Claude's text for errors")
# 인수인계: HANDOFF.md 자동 기록 · CLAUDE.md 준비
hd = tmp/"handoff"; hd.mkdir(); chh = post("/api/conversations")["id"]
post("/api/chat", {"question":"그냥 구조만 설명해줘","conversation_id":chh,"target":"claude","mode":"work","workdir":str(hd),"handoff":True}, raw=True)
ok(not (hd/"HANDOFF.md").exists(), "read-only question is not logged to HANDOFF.md")
ev = post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":chh,"target":"claude","mode":"work","workdir":str(hd),"handoff":True}, raw=True)
ho = (hd/"HANDOFF.md").read_text(encoding="utf-8") if (hd/"HANDOFF.md").exists() else ""
sid2 = get("/api/conversation?id="+chh)["items"][-1].get("claude_session","")
ok("# 작업 인수인계 기록" in ho and "RUN_CMD: npm install express" in ho and "승인 대기" in ho and sid2 and sid2 in ho and any(e["type"]=="summary" for e in ev),
   "paused task logged to HANDOFF.md with session id")
post("/api/chat", {"question":"RUN_CMD: npm install lodash","conversation_id":chh,"target":"claude","mode":"work","workdir":str(hd)}, raw=True)
ok("lodash" not in (hd/"HANDOFF.md").read_text(encoding="utf-8"), "handoff off -> nothing written")
post("/api/chat", {"question":"GPT 작업","conversation_id":chh,"target":"gpt","mode":"work","workdir":str(hd),"handoff":True}, raw=True)
ho = (hd/"HANDOFF.md").read_text(encoding="utf-8"); ok(ho.count("## ") >= 2 and "GPT 작업" in ho and ho.index("RUN_CMD") < ho.index("GPT 작업"), "entries appended in order")
import council_handoff as _ch
ok(_ch.files_from_activity([{"activity":[{"kind":"tool","text":"Write: D:/a/app.py"},{"kind":"tool","text":"$ ls"},{"kind":"tool","text":"Edit: D:/a/app.py"}]}])==["D:/a/app.py"], "changed files from activity")
st = get("/api/handoff/status?workdir="+urllib.parse.quote(str(hd))); ok(st=={"claude_md":False,"rule":False,"handoff":True}, f"handoff status {st}")
r = post("/api/handoff/setup", {"workdir":str(hd)}); cm = (hd/"CLAUDE.md").read_text(encoding="utf-8")
ok(r["created"] and "HANDOFF.md" in cm and _ch.RULE_MARKER in cm and "프로젝트 안내" in cm, "CLAUDE.md created with handoff rule")
r = post("/api/handoff/setup", {"workdir":str(hd)}); ok(not r["created"] and not r["updated"] and (hd/"CLAUDE.md").read_text(encoding="utf-8")==cm, "setup is idempotent")
hd2 = tmp/"handoff2"; hd2.mkdir(); (hd2/"CLAUDE.md").write_text("# 기존 규칙\n- 지키기", encoding="utf-8")
r = post("/api/handoff/setup", {"workdir":str(hd2)}); cm2 = (hd2/"CLAUDE.md").read_text(encoding="utf-8")
ok(r["updated"] and cm2.startswith("# 기존 규칙\n- 지키기\n") and _ch.RULE_MARKER in cm2 and "프로젝트 안내" not in cm2, "existing CLAUDE.md kept, rule appended")
ok(post("/api/handoff/setup", {"workdir":str(tmp/"nope")})[0]==400, "setup needs an existing folder")
html_ = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("claude://resume?session=" in html_ and "openInClaudeApp" in html_ and "handoff:!!S.handoff" in html_, "UI: Claude app resume link and handoff toggle")
ok("item.model === 'Council' && item.debate_dir" in html_ and "dlog" not in html_, "discussion log folder button on the conclusion header")
# 모델 서버 혼잡 (Selected model is at capacity): 대화 모드는 잠시 뒤 한 번 자동 재시도, 안내 문구
import council_core as _ccap
_ccap.CAPACITY_RETRY_DELAY = 0.5
ccp = post("/api/conversations")["id"]
ev = post("/api/chat", {"question":"CAPACITY_ONCE 질문","conversation_id":ccp,"target":"gpt"}, raw=True)
ok([e["type"] for e in ev].count("answer")==1 and "error" not in [e["type"] for e in ev], "capacity error retried once and answered")
ev = post("/api/chat", {"question":"CAPACITY_ALWAYS 질문","conversation_id":ccp,"target":"gpt"}, raw=True)
err = next((e["text"] for e in ev if e["type"]=="error"), "")
ok("일시적으로 붐벼" in err and "at capacity" in err, "capacity error explained")
ok(_ccap.is_capacity_error("API Error: 529 {\"type\":\"overloaded_error\"}") and not _ccap.is_capacity_error("usage limit reached"), "capacity detection")
# 🔁 GPT 사용 한도 → 예비 모델(gpt-6-luna)로 자동 전환 (Codex 앱처럼), 한도 중에는 바로 예비 모델부터
w._gpt_limit.clear()
ul = post("/api/conversations")["id"]
ev = post("/api/chat", {"question":"USAGE_LIMIT 질문","conversation_id":ul,"target":"gpt"}, raw=True)
types = [e["type"] for e in ev]; warn = " ".join(e.get("text","") for e in ev if e["type"]=="warning")
ans = next((e for e in ev if e["type"]=="answer"), {})
ok("answer" in types and "error" not in types and "gpt-6-luna" in warn and "19:28" in warn, f"usage limit → fallback model answered ({warn[:80]})")
ok(w.gpt_limited("account default").get("until_text")=="19:28" and w.gpt_limited("gpt-reserve") and not w.gpt_limited("gpt-6-luna"), "usage limit remembered per model until reset")
ok(w.settings.gpt_fallback()[0] in ("gpt-reserve","gpt-6-luna"), "default fallback starts with Luna Reserve")
calls = []
ans2, used2, frm2 = w.gpt_with_fallback(lambda m: calls.append(m) or "ok", "account default", ["gpt-6-luna"], lambda m: None)
ok(calls==["gpt-6-luna"] and used2=="gpt-6-luna" and frm2=="account default", "while limited, the fallback is used first")
calls = []
ok(w.gpt_with_fallback(lambda m: calls.append(m) or "ok", "gpt-x", ["gpt-6-luna"], lambda m: None)[1]=="gpt-x" and calls==["gpt-x"], "other models unaffected")
w._gpt_limit.clear()
r = post("/api/settings", {"gpt_fallback":"gpt-6-luna, gpt-5-mini"}); ok(r.get("gpt_fallback")==["gpt-6-luna","gpt-5-mini"], "fallback list saved")
ok(post("/api/settings", {"gpt_fallback":"bad name;rm"})[0]==400, "fallback names validated")
post("/api/settings", {"gpt_fallback":""})
ev = post("/api/chat", {"question":"USAGE_LIMIT 질문2","conversation_id":ul,"target":"gpt"}, raw=True)
ok(any(e["type"]=="error" for e in ev), "empty list = no automatic switching")
w._gpt_limit.clear()
# 예비 모델까지 모두 한도 → 시도한 모델을 모두 적은 안내, 그 뒤로는 GPT 를 부르지 않고 바로 안내
post("/api/settings", {"gpt_fallback":["gpt-reserve"]})
ev = post("/api/chat", {"question":"USAGE_LIMIT 질문3","conversation_id":ul,"target":"gpt"}, raw=True)
err = next((e["text"] for e in ev if e["type"]=="error"), "")
ok("account default, gpt-reserve 모두 한도에 도달했습니다 (19:28 이후" in err, f"all limited: tried models listed ({err[:90]})")
calls = []
try: w.gpt_with_fallback(lambda m: calls.append(m) or "ok", "account default", ["gpt-reserve"], lambda m: None); e2 = ""
except w.CliFailure as exc: e2 = str(exc)
ok(calls==[] and "부르지 않았습니다" in e2 and "19:28" in e2, "while everything is limited, GPT is not called at all")
ok("all still limited" in __import__("council_i18n").tr(e2), "all-limited message translated")
w._gpt_limit.clear(); post("/api/settings", {"gpt_fallback":["gpt-6-luna"]})
# 🗑 오류 기록 지우기: 오류 + 답 없이 오류로만 끝난 질문을 화면·검색에서 뺌, 원문 JSONL 은 그대로 (추가만 함)
d = get("/api/conversation?id=" + ul); errs_ = [x for x in d["items"] if x["role"]=="error"]
raw_lines = (pathlib.Path(d["log_path"])).read_text(encoding="utf-8").count("\n")
ok(len(errs_) >= 2, f"chat has errors ({len(errs_)})")
r = post("/api/conversation/errors/delete", {"conversation_id":ul, "message_id":errs_[0]["id"]})
ids = {x["id"] for x in r["detail"]["items"]}
ok(r["removed"]==2 and errs_[0]["id"] not in ids and errs_[0]["failed_message_id"] not in ids and errs_[1]["id"] in ids, "one error + its unanswered question removed")
ok(any(x["role"]=="user" and "USAGE_LIMIT 질문" == x["content"] for x in r["detail"]["items"]), "answered question kept")
r = post("/api/conversation/errors/delete", {"conversation_id":ul})
ok(r["removed"] >= 2 and not any(x["role"]=="error" for x in r["detail"]["items"]), "delete all errors in a chat")
ok(pathlib.Path(d["log_path"]).read_text(encoding="utf-8").count("\n")==raw_lines, "raw JSONL untouched")
ok(not any(h["conversation_id"]==ul for h in get("/api/search?q=" + urllib.parse.quote("USAGE_LIMIT 질문2"))["items"]), "deleted question not in search")
ok(post("/api/conversation/errors/delete", {"conversation_id":ul})["removed"]==0, "nothing left to delete")
ok("deleteErrors(" in html_ and "/api/conversation/errors/delete" in html_, "UI: delete error buttons")
# 🪟 막힌 명령 → 이 PC 에서 직접 실행할 명령 + 멈춘 단계 + 바뀌는 것 (도구 없는 Chat 호출, 결과 기억)
r = post("/api/command/explain", {"command":"rm -rf /c/x && cd \"/d/GenAI Flowboard/my-app\"", "reason":"Dangerous rm", "workdir":"D:\\GenAI Flowboard", "activity":["$ npm test", "Now the unit test."]})
ok(r.get("shell")=="PowerShell" and "Remove-Item" in r.get("command","") and r.get("stage") and r.get("effect") and r.get("by")=="claude", f"explain: native command + stage + effect ({r.get('shell')})")
lg = open(os.environ["FAKE_LOG"], encoding="utf-8").read().split("=====CLAUDE ")[-1]
ok("Now the unit test." in lg and "--disallowedTools" in lg, "explain: activity in the prompt, chat call without tools")
r2 = post("/api/command/explain", {"command":"rm -rf /c/x && cd \"/d/GenAI Flowboard/my-app\""})
ok(r2.get("cached") and r2["command"]==r["command"], "explain: same command is remembered")
r3 = post("/api/command/explain", {"command":"EXPLAIN_FAIL rm x"})
ok(isinstance(r3, tuple) or (isinstance(r3, list) and r3[0] >= 400) or "error" in (r3 if isinstance(r3, dict) else {}), f"explain: unusable answers → error ({str(r3)[:80]})")
ok(post("/api/command/explain", {"command":""})[0]==400, "explain: empty command rejected")
ok("manualRunBox(" in html_ and "/api/command/explain" in html_, "UI: manual run box on blocked command cards")
# 📂 답변 속 PC 경로: 폴더 열기 (파일은 선택만), 없으면 가까운 상위 폴더, 없는 드라이브는 오류
_opened = []
w.reveal_file = lambda p: _opened.append(("file", str(p))) or True
w.open_folder = lambda p: _opened.append(("dir", str(p))) or True
(cw/"made.json").write_text("{}", encoding="utf-8")
r = post("/api/reveal", {"path": str(cw/"made.json")}); ok(r["opened"] and not r["fallback"] and _opened[-1]==("file", str(cw/"made.json")), "reveal: file is selected in its folder")
r = post("/api/reveal", {"path": "`" + str(cw) + "`"}); ok(_opened[-1]==("dir", str(cw)), "reveal: folder opened")
r = post("/api/reveal", {"path": str(cw/"not_yet"/"x.png")}); ok(r["fallback"] and _opened[-1]==("dir", str(cw)), "reveal: missing file → nearest existing folder")
ok(post("/api/reveal", {"path": "a\nb"})[0]==400, "reveal: bad path rejected")
ok(str(w.local_path("~/x")).startswith(os.path.expanduser("~")), "reveal: ~ expanded")
w.reveal_file, w.open_folder = _real_reveal, _real_open
ok("pathChip(" in html_ and "/api/reveal" in html_ and "isLocalPath(" in html_, "UI: path chips with copy/open")
# ↪ 진행 중 끼어들기: Claude 단독 = 진행 중인 작업에 바로 전달 (stream-json 입력), 그 밖에는 대기열(queue), 끝났으면 idle
ij = post("/api/conversations")["id"]
_ij = {}
_tij = _th.Thread(target=lambda: _ij.__setitem__("ev", post("/api/chat", {"question":"INTERJECT_WAIT 작업","conversation_id":ij,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)))
_tij.start()
for _ in range(100):
    if ij in w._inboxes: break
    __import__("time").sleep(0.05)
r = post("/api/chat/interject", {"conversation_id":ij, "text":"바나나로 바꿔줘"})
_tij.join(30)
ans = next((e["item"] for e in _ij.get("ev", []) if e["type"]=="answer"), {})
ok(r.get("state")=="delivered" and r["item"].get("interject") and "끼어든 메시지 받음" in ans.get("content","") and "바나나로 바꿔줘" in ans.get("content",""), f"interject delivered to the running Claude task ({r.get('state')}, {ans.get('content','')[:60]})")
cl = [l for l in open(os.environ["FAKE_LOG"], encoding="utf-8").read().split("=====CLAUDE ") if "INTERJECT_WAIT" in l][-1]
ok("--input-format" in cl and "stream-json" in cl, "Claude run uses stream-json input")
ok(any(x.get("interject") and x["content"]=="바나나로 바꿔줘" for x in get("/api/conversation?id="+ij)["items"]), "interjected message saved in the chat")
ok(post("/api/chat/interject", {"conversation_id":ij, "text":"끝난 뒤"})["state"]=="idle" and ij not in w._inboxes, "after the run: idle (send normally)")
with w._busy_lock: w._busy.add(ij)
ok(post("/api/chat/interject", {"conversation_id":ij, "text":"GPT 진행 중"})["state"]=="queue", "GPT/discussion runs: queued")
with w._busy_lock: w._busy.discard(ij)
lst = [l for l in open(os.environ["FAKE_LOG"], encoding="utf-8").read().split("=====CODEX ")[1:]]
ok(all("--input-format" not in l.split("\n")[0] for l in lst), "GPT never gets stream-json input")
ok("interject(" in html_ and "drainQueue(" in html_ and "/api/chat/interject" in html_, "UI: interject + queue")
# 허용했는데도 Claude Code 가 막은 명령 → 같은 승인 카드 대신 이유 표시 (반복 방지)
cb = post("/api/conversations")["id"]
post("/api/chat", {"question":"BLOCK_ALWAYS: cp -r /d/VQC/program /d/VQC/_backup","conversation_id":cb,"target":"claude","mode":"work","workdir":str(cw),
                   "allow_cmds_once":["cp"]}, raw=True)
a = get("/api/conversation?id="+cb)["items"][-1]; dn = (a.get("cmd_denials") or [{}])[0]
ok(dn.get("still_blocked") and "outside the allowed working directories" in dn.get("reason","") and a.get("paused"), f"allowed-but-blocked detected with reason {dn}")
post("/api/chat", {"question":"BLOCK_ALWAYS: cp -r x y","conversation_id":cb,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
dn = get("/api/conversation?id="+cb)["items"][-1]["cmd_denials"][0]
ok(not dn.get("still_blocked") and dn["prefixes"]==["cp"], "not-yet-allowed command still gets the normal approval card")
html_ = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("function stillBlockedCard" in html_ and "S.rootOk" in html_, "UI: still-blocked card and drive-root warning")
# 대화 모드 → Claude 앱으로 가져가기: 질문·결론·1차 의견·앞선 맥락을 한 문서로 (+ exports/handoff 파일)
cx = post("/api/conversations")["id"]
post("/api/chat", {"question":"앞선 질문 맥락용","conversation_id":cx,"target":"claude"}, raw=True)
post("/api/chat", {"question":"가져갈 토론 질문","conversation_id":cx,"target":"both"}, raw=True)
its = get("/api/conversation?id="+cx)["items"]; council = next(i for i in its if i["model"]=="Council")
r = post("/api/handoff/export", {"conversation_id":cx, "item_id":council["id"]})
ok("AI Council" in r["text"] and "가져갈 토론 질문" in r["text"] and council["content"][:15] in r["text"] and "1차 의견" in r["text"]
   and "앞선 질문 맥락용" in r["text"] and pathlib.Path(r["path"]).read_text(encoding="utf-8")==r["text"] and "handoff" in r["path"], "chat discussion exported for the Claude app")
single = next(i for i in its if i["model"]=="Claude" and not i.get("round"))
r = post("/api/handoff/export", {"conversation_id":cx, "item_id":single["id"]})
ok("앞선 질문 맥락용" in r["text"] and "## 답변 (Claude)" in r["text"] and "가져갈 토론 질문" not in r["text"], "single chat answer exported (only up to that answer)")
ok(post("/api/handoff/export", {"conversation_id":cx, "item_id":"nope"})[0]==400, "export needs a real answer")
html_ = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("takeToClaudeApp" in html_ and "/api/handoff/export" in html_, "UI: take chat to Claude app button")
# ---- 2단계: 대화별 전체 권한 모드 ----
fw = tmp/"fullaccess"; fw.mkdir(); cf = post("/api/conversations")["id"]
ok(get("/api/conversation?id="+cf)["meta"]["full_access"] is False, "full access is off by default")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":cf,"target":"claude","mode":"work","workdir":str(fw)}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read()
ok("bypassPermissions" not in lg and "'acceptEdits'" in lg and not (fw/"cmd_ran.txt").exists(), "off: acceptEdits + allowlist, no bypassPermissions")
ok(post("/api/conversation/full-access", {"id":cf, "enabled":True})[0]==400, "turning on needs the on-screen confirmation")
r = post("/api/conversation/full-access", {"id":cf, "enabled":True, "confirm":"full-access"}); ok(r["meta"]["full_access"] is True, "turned on for this chat")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":cf,"target":"claude","mode":"work","workdir":str(fw)}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); its = get("/api/conversation?id="+cf)["items"]
ok("'--permission-mode', 'bypassPermissions'" in lg and "'acceptEdits'" not in lg and (fw/"cmd_ran.txt").exists(), "on: Claude work runs with bypassPermissions")
ok(its[-1].get("full_access") and [i for i in its if i["role"]=="user"][-1].get("full_access"), "answer and question marked full access")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"그냥 대화","conversation_id":cf,"target":"claude","mode":"chat"}, raw=True)
ok("bypassPermissions" not in open(os.environ["FAKE_LOG"]).read(), "chat mode unaffected even when on")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"GPT 작업","conversation_id":cf,"target":"gpt","mode":"work","workdir":str(fw)}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); ok("workspace-write" in lg and "bypass" not in lg and "danger-full-access" not in lg, "GPT sandbox unchanged")
ok("Progress reports" not in lg, "GPT work prompt has no 📍 report rule (its progress is not shown live)")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"EDIT_FILE 토론 실행","conversation_id":cf,"target":"both","mode":"work","workdir":str(fw),"executor":"claude"}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); claude_calls = [x for x in lg.split("=====CLAUDE")[1:]]
ok(sum("bypassPermissions" in x for x in claude_calls)==1 and any("Implement the agreed conclusion" in x and "bypassPermissions" in x for x in claude_calls)
   and not any("analysis round (read only" in x and "bypassPermissions" in x for x in claude_calls), "discussion: only the implementation step gets full access")
ok(all(("Progress reports" in x) == ("Implement the agreed conclusion" in x) for x in claude_calls if "--system-prompt" in x or "Implement" in x or "analysis round" in x),
   "📍 progress-report rule only in the implementation step")
# MCP: 전체 권한이어도 '항상 허용'한 도구만 — 나머지는 ask 규칙
post("/api/mcp/refresh", {}); post("/api/mcp/allow", {"tool":"mcp__claude_ai_Higgsfield__balance","allowed":True})
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"MCP 작업","conversation_id":cf,"target":"claude","mode":"work","workdir":str(fw),"mcp":True,"mcp_claude":True}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); sf = w.store.data_dir/"full_access_settings.json"
ask = json.loads(sf.read_text(encoding="utf-8"))["permissions"]["ask"] if sf.exists() else []
ok("'--settings'" in lg and "mcp__claude_ai_Higgsfield__generate_video" in ask and "mcp__claude_ai_Higgsfield__balance" not in ask and "mcp__blender__*" in ask,
   f"MCP keeps approvals under full access {ask}")
post("/api/mcp/allow", {"tool":"mcp__claude_ai_Higgsfield__balance","allowed":False})
import council_mcp as _cm
ok(_cm.ask_rules({"servers":[{"name":"blender"}],"tools":[],"allowed":["mcp__blender"]})==[] and _cm.ask_rules({"servers":[{"name":"x"}],"tools":[],"allowed":[]})==["mcp__x__*"], "ask rules per server")
# 새 대화·새 대화로 이어가기에는 넘어가지 않음, 끄면 원래대로
cn = post("/api/conversations")["id"]; ok(get("/api/conversation?id="+cn)["meta"]["full_access"] is False, "new chat starts off")
cc2 = post("/api/conversation/continue", {"id":cf}); ok(get("/api/conversation?id="+cc2["id"])["meta"]["full_access"] is False, "continue-in-new-chat does not carry full access")
post("/api/conversation/full-access", {"id":cf, "enabled":False}); open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"RUN_CMD: npm install lodash","conversation_id":cf,"target":"claude","mode":"work","workdir":str(fw)}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); ok("bypassPermissions" not in lg and "'acceptEdits'" in lg, "turned off: back to acceptEdits + allowlist")
html_ = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("setFullAccess" in html_ and "faBanner" in html_ and "confirm: on ? 'full-access'" in html_, "UI: per-chat toggle, confirmation and banner")
ok(".fabanner[hidden]{display:none}" in html_, "full-access banner really hides when off")
ok("chat_image: S.mode === 'chat'" in html_ and 'id="chatImageToggle"' in html_, "UI: images-in-chat toggle")
import council_core as _cpw
ok(_cpw._is_permission_block("cp with flags requires manual approval to ensure path safety. For security, Claude Code cannot automatically validate cp commands that use flags")
   and not _cpw._is_permission_block("cp: cannot create regular file 'x': Permission denied"), "real CLI denial text (cp with flags) is recognized, shell errors are not")
ok(_cpw._PERMISSION_TEXT.search("cp with flags requires manual approval to ensure path safety") is not None, "manual approval phrase matched directly")
# 동시에 이미지를 만든 두 대화가 서로의 이미지를 가져가지 않음 (Codex 세션 폴더 이름·저장 이름·먼저 가져간 쪽)
import council_image as _ci
_m = ["/x/generated_images/sessA/a.png", "/x/generated_images/sessB/b.png", "/out/council_1_1.png", "/out/council_2_1.png"]
ok(_ci.claim(_m, "결과: /x/generated_images/sessA/a.png", pathlib.Path("/out"), "council_1") == ["/x/generated_images/sessA/a.png", "/out/council_1_1.png"]
   and _ci.claim(_m, "", pathlib.Path("/out"), "council_2") == ["/x/generated_images/sessB/b.png", "/out/council_2_1.png"], "image claim keeps concurrent chats apart")
# 🎨 대화 중 이미지: 대화 모드 + GPT 에서 요청하면 생성 → 화면 표시 + 저장, 이어서 고치기, Claude 가 보기
ci = post("/api/conversations")["id"]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"그냥 인사","conversation_id":ci,"target":"gpt","mode":"chat"}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); ok("CHAT_IMAGE_NOTE" not in lg and "'read-only'" in lg, "images off: normal read-only chat")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"노을 진 바다 그려줘 IMG_REQ","conversation_id":ci,"target":"gpt","mode":"chat","chat_image":True}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); a = get("/api/conversation?id="+ci)["items"][-1]
ok("CHAT_IMAGE_NOTE" in lg and "workspace-write" in lg and a.get("gen_images") and a.get("chat_image")
   and pathlib.Path(a["saved_files"][0]).is_file() and a["save_dir"]==str(tmp/"image"), f"chat image generated, shown and saved to default folder {a.get('save_dir')}")
ok("MARK:RATIO=16:9" in lg, "default ratio 16:9")
first = a["gen_images"][0]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"하늘을 더 어둡게 IMG_REQ","conversation_id":ci,"target":"gpt","mode":"chat","chat_image":True}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); a2 = get("/api/conversation?id="+ci)["items"][-1]
ok("'--image'" in lg and first in lg and "CHAT_IMAGE_REFS" in lg and a2.get("gen_images") and a2["gen_images"][0]!=first, "follow-up edits the image it just made")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"방금 만든 이미지 구도 어때?","conversation_id":ci,"target":"claude","mode":"chat","chat_image":True}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read()
ok("Image files to open with the Read tool" in lg and a2["gen_images"][0] in lg and "CHAT_IMAGE_NOTE" not in lg, "Claude can look at the generated image (no generation)")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"다른 얘기: 파이썬 최신 버전?","conversation_id":ci,"target":"gpt","mode":"chat","chat_image":True}, raw=True)
lg = open(os.environ["FAKE_LOG"]).read(); a3 = get("/api/conversation?id="+ci)["items"][-1]
ok("'--image'" not in lg and not a3.get("gen_images"), "unrelated question: no image re-sent, nothing generated")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"작업 안내 확인","conversation_id":post("/api/conversations")["id"],"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
ok("taskkill /IM python.exe" in open(os.environ["FAKE_LOG"]).read(), "work note forbids killing all python processes (Council runs on Python)")
html_ = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("async function connectionLost" in html_ and "err instanceof TypeError && gotUser" in html_, "UI: dropped connection is diagnosed (server down vs still running)")
import council_commands as _ccm, json as _js
_mf = tmp/"oldcmd"; _mf.mkdir(); (_mf/"cmd_settings.json").write_text(_js.dumps({"allowed":["ls","npm install"]}), encoding="utf-8")
_al = _ccm.CommandStore(_mf).allowed(); ok("npm install" in _al and "sha1sum" in _al and "grep" in _al, "existing allowlist gets new read-only defaults once")
post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":c16,"target":"claude","mode":"work","workdir":str(cw),
                   "allow_cmds_once":["npm install", "rm -rf /;x"]}, raw=True)
ok((cw/"cmd_ran.txt").exists(), "allow once runs the command")
u = [i for i in get("/api/conversation?id="+c16)["items"] if i["role"]=="user"][-1]
ok(u.get("allow_cmds_once")==["npm install"], "invalid prefixes dropped")
(cw/"cmd_ran.txt").unlink()
post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":c16,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
ok(not (cw/"cmd_ran.txt").exists(), "allow once is not remembered")
st = post("/api/commands/allow", {"prefix":"npm install","allowed":True}); ok(any(x["prefix"]=="npm install" for x in st["allowed"]), "always allow saved")
post("/api/chat", {"question":"RUN_CMD: npm install express","conversation_id":c16,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
ok((cw/"cmd_ran.txt").exists(), "always-allowed command runs")
ok(post("/api/commands/allow", {"prefix":"a && b"})[0]==400, "unsafe prefix rejected")
ok(any(x["prefix"]=="python" and x["powerful"] for x in post("/api/commands/allow", {"prefix":"python"})["allowed"]), "powerful command flagged")
ok(not any(x["prefix"]=="npm install" for x in post("/api/commands/reset", {})["allowed"]), "reset to defaults")
st = post("/api/commands/preset", {}); ok({"node","npm","python","git"} <= {x["prefix"] for x in st["allowed"]} and st.get("dev_preset"), "dev preset allowed")
st = post("/api/commands/preset", {"name":"files"}); ok({"cp","mv","robocopy"} <= {x["prefix"] for x in st["allowed"]} and "files" in st.get("presets",{}), "file copy/move preset allowed")
ok(post("/api/commands/preset", {"name":"everything"})[0]==400, "unknown preset rejected")
post("/api/commands/reset", {})
post("/api/chat", {"question":"RUN_CMD: npm install x && echo done","conversation_id":c16,"target":"claude","mode":"work","workdir":str(cw)}, raw=True)
a2 = get("/api/conversation?id="+c16)["items"][-1]
ok(a2.get("cmd_denials") and a2["cmd_denials"][0]["prefixes"]==["npm install"], f"already-allowed echo not listed {a2.get('cmd_denials')}")
import council_commands as cc2
ok(cc2.prefixes_for("cd app && FOO=1 npm run dev | tee log.txt")==["npm run","tee"], f"prefixes {cc2.prefixes_for('cd app && FOO=1 npm run dev | tee log.txt')}")
pf = cc2.prefixes_for('for f in a b; do h=$(sha1sum "$f" | cut -c1-12); echo "$f"; done')
ok(pf==["sha1sum","cut","echo"] and "do" not in pf and "for" not in pf, f"loop keywords skipped, inner commands kept {pf}")
ok("sha1sum" in [x["prefix"] for x in post("/api/commands/reset", {})["allowed"]], "read-only utilities in defaults")
# MCP 목록: 'claude mcp list' 로도 서버 확인 (시작 정보에 없는 서버 포함), 서버 전체 허용 규칙
st = post("/api/mcp/refresh", {})
keys = {x["key"]: x for x in st["servers"]}
ok("blender" in keys and keys["blender"]["status"]=="connected" and "broken" in keys and keys["broken"]["status"]!="connected", f"servers from mcp list {list(keys)}")
st = post("/api/mcp/allow", {"tool":"mcp__blender","allowed":True}); ok(any(x["key"]=="blender" and x["allowed"] for x in st["servers"]), "server-wide allow saved")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"블렌더","conversation_id":post("/api/conversations")["id"],"target":"claude","mcp_claude":True}, raw=True)
ok("mcp__blender" in open(os.environ["FAKE_LOG"]).read(), "server-wide rule passed to --allowedTools")
post("/api/mcp/allow", {"tool":"mcp__blender","allowed":False})
# 진행 상황: 도구를 쓰는 Claude 실행은 stream-json 으로 받아 실시간 표시 + 답변에 작업 기록 저장
cp_ = post("/api/conversations")["id"]; wdp = tmp/"progwork"; wdp.mkdir()
ev = post("/api/chat", {"question":"블렌더 큐브","conversation_id":cp_,"target":"claude","mode":"work","workdir":str(wdp)}, raw=True)
pr = [dict(e["item"], model=e["model"]) for e in ev if e["type"]=="progress"]
ok(any("blender" in e["text"] and "execute_blender_code" in e["text"] for e in pr) and any(e["kind"]=="init" for e in pr), f"live progress events {pr[:3]}")
last = get("/api/conversation?id="+cp_)["items"][-1]
ok(last["content"] and last.get("activity") and last["activity"][-1]["kind"]=="tool", "answer parsed from stream + activity saved")
ev = post("/api/chat", {"question":"그냥 대화","conversation_id":cp_,"target":"claude"}, raw=True)
ok(not [e for e in ev if e["type"]=="progress"] and get("/api/conversation?id="+cp_)["items"][-1]["content"], "plain chat stays non-streaming")
# 📁 프로젝트 · 🔗 다른 대화 참고 (V0.31.0)
pj = post("/api/projects", {"name":"  VQC   2.0 "})["project"]
ok(pj["name"]=="VQC 2.0" and get("/api/projects")["projects"][0]["id"]==pj["id"], "create project")
post("/api/projects/update", {"id":pj["id"], "instructions":"VQC 는 D:\\VQC 개발본 기준으로 답한다", "notes":"결정: Seam Analysis 탭 이름 확정"})
pa = post("/api/conversations", {"project":pj["id"]})["id"]
pb = post("/api/conversations", {"project":pj["id"]})["id"]
po = post("/api/conversations", {"project":"nosuch"})["id"]
ok(get("/api/conversation?id="+pa)["meta"]["project"]==pj["id"] and get("/api/conversation?id="+po)["meta"]["project"] is None, "new chat joins the chosen project (unknown project ignored)")
post("/api/chat", {"question":"이음새 분석 슬라이더 비교 기능 계획 세워줘","conversation_id":pa,"target":"claude"}, raw=True)
post("/api/conversation/rename", {"id":pa, "title":"Seam 슬라이더 계획"})
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"Seam 슬라이더 계획 대화에서 정한 거 이어서 정리해줘","conversation_id":pb,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("## Project: VQC 2.0" in log and "D:\\VQC 개발본 기준" in log and "Seam Analysis 탭 이름 확정" in log, "project instructions + shared notes in prompt")
ok("## Other chats in this project (1)" in log and "이음새 분석 슬라이더 비교 기능" in log, "other chats in the project are listed (recent asks)")
ok('## Excerpt from the chat "Seam 슬라이더 계획"' in log, "a chat mentioned by title is excerpted")
_m = get("/api/conversation?id="+pa)["meta"]
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"다른 대화에서 슬라이더 얘기했던 거 뭐였지","conversation_id":po,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("## The user's other recent chats in Council" in log and "Search results from the user's other chats" in log and "슬라이더" in log.split("Search results")[1][:2000], "chat outside a project: recent chats + keyword search on 'other chat'")
ok("## Project:" not in log, "no project section for a chat without a project")
post("/api/conversation/crossref", {"conversation_id":pb, "on":False})
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"Seam 슬라이더 계획 다시","conversation_id":pb,"target":"claude"}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("## Project: VQC 2.0" in log and "Other chats in this project" not in log and "Excerpt from the chat" not in log and get("/api/conversation?id="+pb)["meta"]["cross_ref"] is False,
   "cross-ref off: project instructions stay, other chats not shown")
post("/api/conversation/project", {"conversation_id":po, "project":pj["id"]})
ok(get("/api/conversation?id="+po)["meta"]["project"]==pj["id"], "move chat into project")
ok(post("/api/conversation/project", {"conversation_id":po, "project":"zzz"})[0]==400, "move to unknown project refused")
# ↕ 순서: 대화·프로젝트를 끌어 옮긴 순서 저장
pj2 = post("/api/projects", {"name":"가 프로젝트"})["project"]
post("/api/conversations/order", {"ids":[pb, pa]})
_li = {x["id"]: x for x in get("/api/conversations")["items"]}
ok(_li[pb]["order"]==0 and _li[pa]["order"]==1 and _li[po]["order"] is None, "conversation order saved (others stay unordered)")
ok([p_["id"] for p_ in post("/api/projects/order", {"ids":[pj["id"], pj2["id"]]})["projects"]]==[pj["id"], pj2["id"]], "project order overrides name order")
ok(post("/api/conversations/order", {"ids":["../x"]})[0]==400, "order rejects bad ids")
post("/api/projects/delete", {"id":pj2["id"]})
post("/api/projects/delete", {"id":pj["id"]})
ok(get("/api/projects")["projects"]==[] and get("/api/conversation?id="+pa)["meta"]["project"] is None, "delete project keeps chats (no project)")
# 🔎 Council 대화 기록 MCP 서버 (stdio JSON-RPC, 읽기 전용)
_msgs = [{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}, {"jsonrpc":"2.0","method":"notifications/initialized"},
         {"jsonrpc":"2.0","id":2,"method":"tools/list"},
         {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"search_chats","arguments":{"query":"슬라이더"}}},
         {"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"read_chat","arguments":{"chat_id":pa}}},
         {"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"list_chats","arguments":{"project":"none"}}},
         {"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"read_chat","arguments":{"chat_id":"../../etc"}}},
         {"jsonrpc":"2.0","id":7,"method":"nope"}]
_before = {f.name: f.stat().st_mtime for f in (w.store.data_dir/"conversations").glob("*.meta.json")}
_p = _sp.run([sys.executable, str(ROOT/"council_history_mcp.py"), "--data", str(w.store.data_dir), "--current", pb], input="\n".join(json.dumps(m, ensure_ascii=False) for m in _msgs)+"\n",
             capture_output=True, text=True, encoding="utf-8", timeout=60)
_r = {x["id"]: x for x in map(json.loads, _p.stdout.splitlines())}
ok(_r[1]["result"]["capabilities"]=={"tools":{}} and [t["name"] for t in _r[2]["result"]["tools"]]==["list_projects","list_chats","search_chats","read_chat"], "history MCP: initialize + tools/list")
ok("Seam 슬라이더 계획" in _r[3]["result"]["content"][0]["text"] and "슬라이더" in _r[4]["result"]["content"][0]["text"] and "#0 [user" in _r[4]["result"]["content"][0]["text"], "history MCP: search + read")
ok(_r[6]["result"]["isError"] and "error" in _r[7] and len(_r)==7, "history MCP: bad id is a tool error, unknown method an RPC error, notifications get no reply")
ok(_before == {f.name: f.stat().st_mtime for f in (w.store.data_dir/"conversations").glob("*.meta.json")}, "history MCP never writes meta files")
_dk = get("/api/history/desktop-config")
ok(_dk["config"]["mcpServers"]["ai-council"]["args"][0].endswith("council_history_mcp.py") and "--current" not in _dk["config"]["mcpServers"]["ai-council"]["args"], "Claude desktop app config for history MCP")
# 💾 대화 기록 경로: 화면 맨 아래 표시·복사, 탐색기에서 보기
_d = get("/api/conversation?id="+ct2)
ok(pathlib.Path(_d["log_path"]).is_file() and _d["log_path"].endswith(ct2+".jsonl") and pathlib.Path(_d["log_path"]).is_absolute(), f"conversation detail has absolute log path {_d['log_path']}")
_r = post("/api/conversation/reveal", {"conversation_id":ct2})
ok(_r["path"]==_d["log_path"] and _r["opened"] in (True, False), "reveal returns the log path")
# 🎨 토론 중 GPT 가 이미지 도구를 쓰면: 단독 대화처럼 이미지 표시·저장, 답변 속 로컬 경로 링크는 이름만 (결론 카드에도 이미지)
os.environ["CODEX_HOME"] = str(tmp/"dbgcodex")
cdi = post("/api/conversations")["id"]
post("/api/chat", {"question":"DEBATE_IMG 팀 피드 UI 시안 이미지로 보여줘","conversation_id":cdi,"target":"both","mode":"chat"}, raw=True)
its = get("/api/conversation?id="+cdi)["items"]
g1 = [x for x in its if x.get("model")=="GPT" and x.get("round")==1]
ok(g1 and len(g1[0].get("gen_images") or [])==1 and "generated_images" not in g1[0]["content"] and "시안 PNG 열기 (아래 이미지)" in g1[0]["content"]
   and pathlib.Path(g1[0]["saved_files"][0]).is_file(), f"debate: GPT image shown + saved, path link stripped {g1 and g1[0]}")
ok(its[-1]["model"]=="Council" and len(its[-1].get("gen_images") or [])==1, "debate: conclusion card shows the image too")
ok(not [x for x in its if x.get("model")=="Claude" and x.get("gen_images")], "debate: Claude answers get no images")
# 작성(초안 → 검토) 흐름: GPT 초안이 만든 이미지도 표시 (V0.29.5 — 초안 호출에 post 가 있어 빠지던 문제)
cdw = post("/api/conversations")["id"]
post("/api/chat", {"question":"DEBATE_IMG 우리 서비스 시안 이미지 만들어줘","conversation_id":cdw,"target":"both","mode":"chat"}, raw=True)
its = get("/api/conversation?id="+cdw)["items"]
gd = [x for x in its if x.get("model")=="GPT" and x.get("flow")=="write"]
ok(gd and len(gd[0].get("gen_images") or [])==1 and "generated_images" not in gd[0]["content"], f"write flow: GPT draft image shown {gd and gd[0]}")
ok(its[-1]["model"]=="Council" and its[-1].get("flow")=="write" and len(its[-1].get("gen_images") or [])==1, f"write flow: final card shows the image {its[-1]}")
src = next((tmp/"dbgcodex"/"generated_images").rglob("*.png"))
r = urllib.request.urlopen(B + "/api/localimage?path=" + urllib.parse.quote("/" + str(src).replace(chr(92), "/")))
ok(r.status==200 and r.headers["Content-Type"]=="image/png", "localimage serves Codex generated image (leading slash ok)")
def _code(path):
    try: return urllib.request.urlopen(B + "/api/localimage?path=" + urllib.parse.quote(path)).status
    except urllib.error.HTTPError as e: return e.code
ok(_code(str(ROOT/"assets"/"council.png"))==404 and _code(str(tmp/"dbgcodex"/"x.txt"))==404 and _code(str(src.parent/".."/".."/".."/"image"))==404,
   "localimage refuses files outside the Codex/image folders and non-images")
# 🎨 대화 중 이미지: 비율·장수, ⚙ 저장 폴더 설정, 다운로드, 예전 이미지 모드 요청 호환
ci = post("/api/conversations")["id"]; outd = tmp/"imgout"
os.environ["CODEX_HOME"] = str(tmp/"nocodex")
st = get("/api/settings"); ok(st["image_dir"]==str(tmp/"image") and not st["image_dir_custom"], f"settings default image folder {st}")
# ⚙ 기본 기능: 이미지·웹 검색·MCP 기본은 모두 켬, 환경설정에서 바꿈 (data/settings.json)
ok(st["features"]=={"image":True,"web":True,"mcp_claude":True,"mcp_gpt":True}, f"default features all on {st.get('features')}")
st = post("/api/settings", {"features":{"web":False,"mcp_gpt":False,"bogus":True}})
ok(st["features"]=={"image":True,"web":False,"mcp_claude":True,"mcp_gpt":False} and "bogus" not in json.loads((w.store.data_dir/"settings.json").read_text(encoding="utf-8"))["features"], f"features saved {st['features']}")
ok(post("/api/settings", {"features":"on"})[0]==400, "features must be an object")
post("/api/settings", {"features":{"web":True,"mcp_gpt":True}})
ok(post("/api/settings", {"image_dir":"relative/path"})[0]==400, "settings: image folder must be a full path")
st = post("/api/settings", {"image_dir":str(outd)}); ok(st["image_dir_custom"] and outd.is_dir(), "settings: custom image folder created and saved")
ok(json.loads((w.store.data_dir/"settings.json").read_text(encoding="utf-8"))["image_dir"]==str(outd.resolve()), "settings stored in data/settings.json")
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"노을 지는 바다 IMG_REQ","conversation_id":ci,"target":"gpt","mode":"chat","chat_image":True,"image_ratio":"9:16","image_count":2}, raw=True)
it = get("/api/conversation?id="+ci)["items"][-1]
saved = sorted(outd.glob("council_*.png"))
ok(len(saved)==2 and len(it["gen_images"])==2 and it["save_dir"]==str(outd.resolve()) and it.get("image_ratio")=="9:16", f"saved to settings folder, 2 images {saved}")
ok([x.name.rsplit("_",1)[-1] for x in saved]==["1.png","2.png"], f"no duplicates: GPT's copy and the tool original counted once {saved}")
os.environ["FAKE_NO_COPY"] = "1"  # GPT 가 저장 폴더에 복사하지 않은 경우 → 도구 원본을 가져옴
for x in outd.glob("*.png"): x.unlink()
post("/api/chat", {"question":"한 장 더 IMG_REQ","conversation_id":ci,"target":"gpt","mode":"chat","chat_image":True}, raw=True)
saved1 = sorted(outd.glob("council_*.png")); del os.environ["FAKE_NO_COPY"]
ok(len(saved1)==1 and saved1[0].name.endswith("_1.png") and len(get("/api/conversation?id="+ci)["items"][-1]["gen_images"])==1, f"tool original copied when GPT did not save {saved1}")
ok(it.get("gen_sizes")==["1×1","1×1"], f"pixel size recorded {it.get('gen_sizes')}")
pr = open(os.environ["FAKE_LOG"]).read()
ok("workspace-write" in pr and "MARK:RATIO=9:16" in pr, "codex called with write sandbox and chosen ratio")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"포스터 하나","conversation_id":ci,"target":"gpt","mode":"chat","chat_image":True,"image_ratio":"ask"}, raw=True)
ok("MARK:RATIO=ASK" in open(os.environ["FAKE_LOG"]).read(), "ratio 'ask': GPT asks before generating")
rel = it["gen_images"][0].replace("\\","/").split("/attachments/"+ci+"/")[1]
r_ = urllib.request.urlopen(B+"/api/attachment?conversation_id="+ci+"&file="+urllib.parse.quote(rel)+"&download=1")
ok(r_.status==200 and r_.headers["Content-Disposition"].startswith("attachment; filename*=UTF-8''council_"), "generated image downloadable")
ok("Content-Disposition" not in urllib.request.urlopen(B+"/api/attachment?conversation_id="+ci+"&file="+urllib.parse.quote(rel)).headers, "normal view is inline")
its = get("/api/conversation?id="+ci)["items"]; gi = max(k for k, x in enumerate(its) if x.get("save_dir"))
r = post("/api/folder/open", {"conversation_id":ci,"index":gi}); ok(r["path"]==str(outd.resolve()) or r["path"]==str(outd), f"open folder returns saved dir {r}")
ok(post("/api/folder/open", {"conversation_id":ci,"index":0})[0]==400, "folder open only for saved image dirs")
ok(post("/api/settings/open", {})["path"]==str(outd.resolve()), "settings: open image folder")
# 예전 이미지 모드 요청 → 대화 + 이미지(GPT)로 처리
ev = post("/api/chat", {"question":"고양이 일러스트","conversation_id":ci,"target":"claude","mode":"image","image_ratio":"landscape"}, raw=True)
its = get("/api/conversation?id="+ci)["items"]
ok(its[-1]["model"]=="GPT" and its[-2].get("mode")=="chat", "legacy image mode request -> chat + GPT image")
st = post("/api/settings", {"image_dir":""}); ok(not st["image_dir_custom"] and st["image_dir"]==str(tmp/"image"), "settings: reset to default")
# 🖥 앱 창: 창 열기 방식 설정, 아이콘, 바로가기, 앱 창 실행 인수
ok(get("/api/settings")["window_mode"]=="app", "window mode defaults to app window")
ok(post("/api/settings", {"window_mode":"browser"})["window_mode"]=="browser" and w.settings.window_mode()=="browser", "window mode: browser tab saved")
ok(post("/api/settings", {"window_mode":"weird"})["window_mode"]=="app", "window mode: unknown -> app")
fav = urllib.request.urlopen(B+"/favicon.png"); ok(fav.headers["Content-Type"]=="image/png" and fav.read()[:8]==b"\x89PNG\r\n\x1a\n", "favicon served")
if os.name != "nt" and sys.platform != "darwin":
    r = post("/api/shortcuts", {}); ok(r[0]==400 and "Windows" in r[1].get("error",""), "shortcuts: unsupported OS message")
import council_app
calls = []
_popen, _wb, _find = council_app.subprocess.Popen, council_app.webbrowser.open, council_app.find_app_browser
council_app.subprocess.Popen = lambda args, **kw: calls.append(("popen", args))
council_app.webbrowser.open = lambda url: calls.append(("tab", url))
council_app.find_app_browser = lambda: "/fake/msedge"
ok(council_app.open_window("http://127.0.0.1:8765", "app")=="app" and calls[-1]==("popen", ["/fake/msedge", "--app=http://127.0.0.1:8765", "--window-size=1400,900"]), "app window: --app launch")
ok(council_app.open_window("http://127.0.0.1:8765", "browser")=="browser" and calls[-1]==("tab", "http://127.0.0.1:8765"), "browser mode: normal tab")
council_app.find_app_browser = lambda: None
ok(council_app.open_window("http://x", "app")=="browser", "no Edge/Chrome -> browser tab")
council_app.subprocess.Popen, council_app.webbrowser.open, council_app.find_app_browser = _popen, _wb, _find
if os.name != "nt":
    ok(council_app.register_link() is False, "aicouncil:// link registration is Windows only")
ok(w.FROM_LINK is False, "normal start is not a link start")
# 긴 대화: 수동 압축 · 새 대화로 이어가기 (원문은 그대로, 새 대화는 요약을 맥락으로)
cl = post("/api/conversations")["id"]
for k in range(4): post("/api/chat", {"question":f"긴 대화 {k} " + "가"*50,"conversation_id":cl,"target":"claude"}, raw=True)
n_before = len(get("/api/conversation?id="+cl)["items"])
r = post("/api/conversation/summarize", {"id":cl}); ok(r["result"]["status"]=="updated" and r["meta"]["summary"], f"manual compress {r['result']}")
ok(len(get("/api/conversation?id="+cl)["items"])==n_before, "compress keeps originals")
r = post("/api/conversation/continue", {"id":cl}); nid = r["id"]
nm = get("/api/conversation?id="+nid)["meta"]; om = get("/api/conversation?id="+cl)["meta"]
ok(nm["summary"] and nm["continued_from"]==cl and om["continued_to"]==nid and "(이어서)" in nm["title"], "continue: new chat carries summary")
open(os.environ["FAKE_LOG"],"w").close()
post("/api/chat", {"question":"이어서 질문","conversation_id":nid,"target":"claude"}, raw=True)
ok("Summary carried over from the previous conversation" in open(os.environ["FAKE_LOG"]).read(), "continued chat sends carried summary to model")
# 로그인 만료: 오류에 로그인 안내 + 왼쪽 아래 로그인 필요 표시
ca = post("/api/conversations")["id"]
ev = post("/api/chat", {"question":"AUTH_EXPIRED","conversation_id":ca,"target":"claude"}, raw=True)
me = [e for e in ev if e["type"]=="model_error"]
ok(me and "claude auth login" in me[0]["text"] and "만료" in me[0]["text"], "expired login -> sign-in hint")
import council_versions as _cv
ok("claude" in _cv._expired, "expired login marked for versions panel")
post("/api/chat", {"question":"다시","conversation_id":ca,"target":"claude"}, raw=True)
ok("claude" not in _cv._expired, "successful call clears expired mark")
# 한국어/English: 브라우저가 X-Lang: en 을 보내면 서버 안내·오류 문구를 영어로, 기록 원문은 그대로
import re as _re, council_i18n as i18n
def get_en(p): return json.loads(urllib.request.urlopen(urllib.request.Request(B+p, headers={"X-Lang":"en"})).read())
items_en = get_en("/api/conversation?id="+c15)["items"]
ok(any(i["role"]=="edit" and i["content"].startswith("Changes reverted") for i in items_en), "X-Lang en translates records")
ok(any(i["role"]=="edit" and i["content"].startswith("변경을 되돌렸습니다") for i in get("/api/conversation?id="+c15)["items"]), "stored records stay Korean")
try: urllib.request.urlopen(urllib.request.Request(B+"/api/conversation?id=bad!", headers={"X-Lang":"en"})); ok(False, "bad id")
except urllib.error.HTTPError as e: ok(json.loads(e.read())["error"] == "Invalid conversation ID.", "X-Lang en translates errors")
ok(all(sorted(_re.findall(r"\{[a-z]\}", ko)) == sorted(_re.findall(r"\{[a-z]\}", en)) for ko, en in i18n.PAIRS), "i18n placeholders match")
html = (pathlib.Path(w.__file__).parent/"web"/"index.html").read_text(encoding="utf-8")
ok("X-Lang" in html and "applyStaticLang" in html and 'id="langBtn"' in html, "UI language switch present")
# ---- 토큰 사용량 · 절약 (V0.19.0) ----
ct = post("/api/conversations")["id"]
post("/api/chat", {"question":"토큰 테스트","conversation_id":ct,"target":"both"}, raw=True)
its = get("/api/conversation?id="+ct)["items"]
g = next(i for i in its if i["model"]=="GPT" and i.get("round")==1); c = next(i for i in its if i["model"]=="Claude" and i.get("round")==1)
cn = next(i for i in its if i["model"]=="Council")
ok(g.get("tokens")=={"total":12345} and c["tokens"]["total"]==7142 and c["tokens"]["cache_read"]==5000 and c["tokens"]["output"]==42, f"tokens recorded {g.get('tokens')} {c.get('tokens')}")
ok(cn.get("tokens",{}).get("total")==7142, "conclusion tokens recorded")
u = get("/api/status")["usage"]; ok(u["tokens_today"]["gpt"]>=12345*2 and u["tokens_today"]["claude"]>=7142*3, f"daily token totals {u['tokens_today']}")
# 💰 절약 모드는 V0.30.0 에서 없앰: 예전 요청의 saver 값은 무시 — 모델은 각 CLI 기본 동작(노력 수준을 넘기지 않음), 토론은 쟁점이면 2라운드
open(os.environ["FAKE_LOG"],"w").close()
ev = post("/api/chat", {"question":"DISPUTE 예전 절약 요청","conversation_id":ct,"target":"both","saver":True}, raw=True)
log = open(os.environ["FAKE_LOG"]).read()
ok("round 2 (disputed" in log and "Token saver mode" not in log and "model_reasoning_effort" not in log and "--effort" not in log,
   "saver removed: old saver flag ignored, CLI defaults, disputes get round 2")
# 지난 토론은 결론만, 가장 최근 토론은 1라운드도
st = w.store
cs = post("/api/conversations")["id"]
for q in ("첫 토론", "둘째 토론"):
    st.append_message(cs, "user", q, "사용자", target="both")
    st.append_message(cs, "assistant", f"{q} GPT1라운드", "GPT", round=1)
    st.append_message(cs, "assistant", f"{q} Claude1라운드", "Claude", round=1)
    st.append_message(cs, "assistant", f"{q} GPT검토", "GPT", round=2)
    st.append_message(cs, "assistant", f"{q} 결론", "Council")
ctx, _ = cc.build_context(st, cs)
ok("첫 토론 결론" in ctx and "첫 토론 GPT1라운드" not in ctx and "둘째 토론 GPT1라운드" in ctx and "검토" not in ctx, "older discussions keep only the conclusion")
# 맥락 창 시작 고정 (프롬프트 캐시)
ck = post("/api/conversations")["id"]
for k in range(4): st.append_message(ck, "user" if k%2==0 else "assistant", f"고정{k} " + "다"*15000, "사용자" if k%2==0 else "GPT")
ctx1, i1 = cc.build_context(st, ck)
st.append_message(ck, "user", "고정4 " + "다"*15000, "사용자")
ctx2, i2 = cc.build_context(st, ck)
ok(ctx2.startswith(ctx1) and i2["recent_from"]==i1["recent_from"], "context prefix stays identical while under budget (cache hits)")
for k in range(5, 12): st.append_message(ck, "user" if k%2==0 else "assistant", f"고정{k} " + "다"*15000, "사용자" if k%2==0 else "GPT")
ctx3, i3 = cc.build_context(st, ck)
ok(i3["recent_from"] > i1["recent_from"] and len(ctx3) <= cc.RECENT_BUDGET_CHARS * cc.STICKY_REFILL + 500
   and st.get_meta(ck)["context_from"] == i3["recent_from"], f"window jumps forward and refills to 60% ({len(ctx3)})")
st.append_message(ck, "assistant", "고정12 짧음", "GPT")
ctx4, i4 = cc.build_context(st, ck)
ok(ctx4.startswith(ctx3) and i4["recent_from"]==i3["recent_from"], "after the jump the prefix is fixed again")
ok(cc.RECENT_BUDGET_CHARS >= 100000 and cc.SUMMARY_TRIGGER_CHARS > cc.RECENT_BUDGET_CHARS, "context sized like the GPT/Claude apps (summary only when nearly full)")
import council_core as _cc2
ok(_cc2.token_usage("gpt", {"stderr":"model: x\ntokens used: 1,234\n"})=={"total":1234} and _cc2.token_usage("gpt", {"stderr":""})=={}, "codex token line parsed")
srv.shutdown(); shutil.rmtree(tmp)
print("ALL PASS; temp data removed")

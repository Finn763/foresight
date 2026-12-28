"""Read-only notification cursor and deterministic handling of retries in one tab."""

import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx

from predictor.nextgen import views
from predictor.nextgen.common import Config, dashboard_instance
from predictor.nextgen.db import Ledger
from predictor.web import server


def test_only_local_clients_can_read_urgent_titles_without_changing_history(tmp_path, monkeypatch):
    db = Ledger(
        Config.model_construct(
            home=tmp_path / "a", database_url=None, provider="none", offline=True
        )
    )
    db.init()
    monkeypatch.setattr(server, "Settings", lambda: SimpleNamespace(db_path=tmp_path / "legacy.db"))
    assert views.notifications(db) == dict(
        instance=dashboard_instance(db.home), count=0, latest=None
    )
    stamp = db.now()
    with db.tx(write=True) as t:
        for i, level in enumerate(("important", "error", "critical", "review", "info")):
            t.insert(
                "alerts",
                id=str(i),
                level=level,
                title=f"标题{i}",
                detail="only-in-detail",
                question_id=None,
                created_at=stamp,
            )
    before = db.integrity()

    async def read(mode):
        app = server.create_app(mode)
        app.state.next_config = db.config
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", trust_env=False
        ) as client:
            return await client.get("/api/v2/notifications")

    assert asyncio.run(read("public")).status_code == 404
    response = asyncio.run(read("internal"))
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert "only-in-detail" not in response.text
    notices = response.json()
    assert notices == views.overview(db)["notifications"] == views.notifications(db)
    assert notices["count"] == 4 and notices["latest"]["title"] == "标题3"
    assert notices["latest"]["level"] == "review"
    assert db.integrity() == before


def test_notice_cursor_tracks_interruptions_and_resets_without_screen_or_network():
    module = Path(server.__file__).with_name("static") / "next.js"
    program = r"""
    const assert = require("node:assert/strict");
    const code = require("node:fs").readFileSync(process.argv[1],"utf8");
    const section = code.slice(code.indexOf("let noticeBase;"),code.indexOf("function failure("));
    const view={ hidden:true, draws:0, replaceChildren(...items) {this.draws++;this.items=items;} };
    const hooks={};
    let scheduled, response;
    const context={
      $: (id) => { assert.equal(id,"#incoming"); return view; },
      document:{ hidden:false,addEventListener(key,fn) {hooks[key]=fn;} },
      setTimeout: (fn,delay) => {scheduled={fn,delay}; return 1;},
      clearTimeout: () => {scheduled=null;}, AbortController,
      button: (cls,fn,title) => ({title,fn}), icon:x=>x,
      badge: x=>x, el:(tag,cls,text)=>({text}),
      read:async (path,ctrl)=>{assert.equal(path,"/api/v2/notifications");assert.ok(!ctrl.signal.aborted);
        if(!response)throw new Error("offline"); return response;},
    };
    require("node:vm").runInNewContext(section,context);
    const base={instance:"a",count:0,latest:null};
    const newer={instance:"a",count:2,latest:{id:"last",level:"important",title:"<untrusted>"}};
    assert.equal(context.noticeDelta(base,newer),2);
    assert.throws(()=>context.noticeDelta(base,{...newer,count:-1}));
    assert.throws(()=>context.noticeDelta(base,{...newer,latest:null}));
    assert.equal(context.noticeDelta(newer,{...newer,instance:"b"}),null);
    assert.equal(context.noticeDelta(newer,base),null);
    assert.equal(context.noticeDelta(newer,{...newer,latest:{...newer.latest,id:"changed"}}),null);
    (async()=>{
      context.showIncoming(base); context.followNotices();
      assert.equal(scheduled.delay,60000);
      response=newer;
      await scheduled.fn();
      assert.equal(view.hidden,false);
      assert.equal(view.items[2].text,"<untrusted>");
      const draws=view.draws;
      await scheduled.fn();
      assert.equal(view.draws,draws);
      view.items.at(-1).fn();
      assert.equal(view.hidden,true);
      response=null;
      await scheduled.fn();
      assert.equal(view.hidden,true);
      await scheduled.fn();
      assert.equal(view.hidden,false);
      assert.match(view.items[1],/连接暂时中断/);
      context.document.hidden=true;
      hooks.visibilitychange();
      assert.equal(scheduled,null);
      context.document.hidden=false;
      hooks.visibilitychange();
      assert.equal(scheduled.delay,0);
      response=newer;
      await scheduled.fn();
      assert.equal(view.hidden,true);
    })().catch(error=>{console.error(error);process.exitCode=1;});
    """
    subprocess.run(["node", "-e", program, str(module)], check=True, timeout=20)

"use strict";

// Independent from the setup wizard, monitoring scope, Agent and delivery.
const historyView = (() => {
  let activeProfile,
    draft,
    revision = 0,
    timer,
    currentJob;
  const number = (value) => Number(value || 0).toLocaleString("zh-CN");
  const date = (value) =>
    new Date(value * 1000).toLocaleString("zh-CN", { hour12: false });
  const profile = () =>
    canConfigureAccount()
      ? accountReport?.selected?.profile_id || settings.active_profile
      : "";
  const fields = ["query", "from", "to", "format", "size", "directory", "mask"];
  function remember() {
    if (!draft || !$("#history-form")) return;
    for (const key of fields) {
      const el = $("#history-" + key);
      draft[key] = el.type === "checkbox" ? el.checked : el.value;
    }
  }
  function leave() {
    remember();
    clearTimeout(timer);
    revision++;
  }
  function refreshAccount() {
    if (profile() !== activeProfile) render();
  }
  function refreshButton() {
    const start = $("#history-start");
    if (!start) return;
    start.disabled =
      !draft.chat ||
      !$("#history-directory").value ||
      currentJob?.status === "running" ||
      currentJob === undefined;
  }
  function render() {
    leave();
    const instance = revision;
    if (activeProfile !== profile() || !draft) {
      activeProfile = profile();
      draft = {
        query: "",
        from: "",
        to: "",
        format: "txt",
        size: "96",
        mask: true,
        directory: "",
        chat: null,
        rows: [],
        next: null,
        searched: false,
      };
      currentJob = undefined;
    }
    const container = $("#content");
    if (!activeProfile) {
      container.innerHTML = card(
        "先确认本机账号",
        '<p class="muted">导出只需要一个已连接且资料可读的账号。完成接入设置的第一步，即可返回这里。</p><button id="history-account" class="primary">查看账号</button>',
      );
      bind("history-account", () => {
        setupStep = 1;
        navigate("setup");
      });
      return;
    }

    container.innerHTML = `
      <section id="history-status" class="card" aria-live="polite" hidden></section>
      <div id="history-form" class="history-grid">
        <section class="card history-picker">
          <h2>选择会话</h2>
          <p class="muted history-owner">当前账号 · ${escape(accountReport.selected?.label)}</p>
          <div class="field-action">
            <input id="history-query" type="search" autocomplete="off" maxlength="100" placeholder="群名、昵称、备注或微信号" aria-label="搜索会话">
            <button id="history-search">搜索</button>
          </div>
          <div id="history-results" role="group" aria-label="导出会话搜索结果"></div>
          <button id="history-next" class="text-button" hidden>加载更多</button>
          <p id="history-hint" role="status" class="muted"></p>
        </section>
        <section class="card history-settings">
          <h2>导出选项</h2>
          <div id="history-target" class="selected-value"></div>
          <div class="form">
            <div class="history-pair">
              <label>开始日期<input type="date" id="history-from"></label>
              <label>结束日期<input type="date" id="history-to"></label>
            </div>
            <p class="history-help muted">按本机日期，含结束日。留空导出本机全部可读历史。</p>
            <div class="history-pair">
              <label>文件格式<select id="history-format">
                <option value="txt">TXT · 给 AI 阅读</option>
                <option value="jsonl">JSONL · 结构化分析</option>
              </select></label>
              <label>每卷大小<select id="history-size">
                <option value="32">32 KiB · 小卷</option>
                <option value="96">96 KiB · 标准</option>
                <option value="512">512 KiB · 大卷</option>
                <option value="2048">2 MiB · 批处理</option>
                <option value="0">单文件</option>
              </select></label>
            </div>
            <p id="history-format-hint" class="history-help muted"></p>
            <label class="check"><input type="checkbox" id="history-mask"><span><strong>用代号替代会话名和发言人</strong><small>同一人在各卷中使用相同代号。正文与引用里的个人信息仍会保留。</small></span></label>
            <div><label for="history-directory">保存位置</label>
              <div class="field-action history-destination">
                <input id="history-directory" readonly placeholder="选择本地文件夹">
                <button id="history-pick">选择文件夹</button>
              </div>
            </div>
          </div>
          <div class="actions"><button id="history-start" class="primary" disabled>开始导出</button>
          <span class="muted">仅保存到本机，不会调用模型或发送消息</span></div>
          <p class="history-disclosure muted">文件为明文，请选择安全的非同步目录。图片、语音等保留类型标记，不含附件原件。</p>
        </section>
      </div>`;
    for (const key of fields) {
      const el = $("#history-" + key);
      if (el.type === "checkbox") el.checked = draft[key];
      else el.value = draft[key];
      el.addEventListener("change", remember);
    }
    $("#history-directory").title = draft.directory;
    const formatHint = () => {
      $("#history-format-hint").textContent =
        ($("#history-format").value === "txt"
          ? "带时间、发言人和消息编号。"
          : "按 ChatLab 格式逐行保存，可用脚本处理。") +
        ($("#history-size").value === "0"
          ? "超长记录可能超过模型输入上限。"
          : "按完整消息分卷，大小为目标值。");
    };
    $("#history-format").addEventListener("change", formatHint);
    $("#history-size").addEventListener("change", formatHint);
    formatHint();
    function showChoices() {
      const list = $("#history-results");
      list.replaceChildren();
      for (const row of draft.rows) {
        const b = document.createElement("button");
        const tag =
          row.username === "filehelper" ? "助手" : row.group ? "群聊" : "私聊";
        b.innerHTML = `<span>${escape(row.name)}</span><small>${tag} · ${escape(row.alias || row.username)}</small>`;
        b.title = row.username;
        b.setAttribute(
          "aria-pressed",
          String(draft.chat?.username === row.username),
        );
        b.addEventListener("click", () => {
          draft.chat = row;
          list
            .querySelectorAll("button")
            .forEach((item) =>
              item.setAttribute("aria-pressed", String(item === b)),
            );
          showTarget();
        });
        list.append(b);
      }
      $("#history-next").hidden = draft.next === null;
      $("#history-hint").textContent = !draft.searched
        ? "输入关键词搜索，或直接点搜索浏览本机联系人和群聊。"
        : !draft.rows.length
          ? "没有匹配的会话，试试备注或微信号。"
          : "仅导出所选会话在这台 Mac 上已有的消息。";
      showTarget();
    }
    function showTarget() {
      const chat = draft.chat;
      $("#history-target").innerHTML = chat
        ? `<strong>${escape(chat.name)}</strong><small>${escape(chat.alias && chat.alias !== chat.username ? chat.alias + " · " + chat.username : chat.username)}</small>`
        : "请先从搜索结果中选择一个会话";
      refreshButton();
    }
    let searching = false;
    async function search(more) {
      if (searching) return;
      searching = true;
      remember();
      const query = draft.query;
      const offset = more ? draft.next : 0;
      if (!more) {
        draft.chat = null;
        draft.next = null;
        draft.rows = [];
        draft.searched = false;
        showChoices();
      }
      $("#history-hint").textContent = "正在查找本机会话…";
      $("#history-next").disabled = $("#history-search").disabled = true;
      try {
        const value = await quietAction("history-search", {
          profile_id: activeProfile,
          query,
          offset,
        });
        if (instance !== revision || $("#history-query").value !== query)
          return;
        draft.rows = more ? draft.rows.concat(value.items) : value.items;
        draft.next = value.next_offset ?? null;
        draft.searched = true;
        showChoices();
      } catch (e) {
        if (instance === revision) $("#history-hint").textContent = e.message;
      } finally {
        searching = false;
        if (instance === revision)
          $("#history-next").disabled = $("#history-search").disabled = false;
      }
    }
    bind("history-search", () => search(false));
    bind("history-next", () => search(true));
    $("#history-query").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) search(false);
    });
    $("#history-query").addEventListener("input", () => {
      draft.searched = false;
      draft.rows = [];
      draft.next = null;
      draft.chat = null;
      showChoices();
    });
    bind("history-pick", async () => {
      const directory = await nativePick("choose-directory");
      if (directory && instance === revision) {
        const el = $("#history-directory");
        el.value = el.title = directory;
        remember();
        refreshButton();
      }
    });
    bind("history-start", async () => {
      remember();
      if (!draft.chat || !draft.directory || activeProfile !== profile())
        return;
      if (draft.from && draft.to && draft.to < draft.from) {
        notice("结束日期不能早于开始日期。", true);
        $("#history-to").focus();
        return;
      }
      const data = {
        profile_id: activeProfile,
        chat_id: draft.chat.username,
        directory: draft.directory,
        from: draft.from,
        to: draft.to,
        format: draft.format,
        part_kib: Number(draft.size),
        mask_names: draft.mask,
      };
      const dates =
        draft.from || draft.to
          ? `${draft.from || "最早"} 至 ${draft.to || "最近"}`
          : "本机全部可读历史";
      if (
        !(await confirmAction(
          `将「${draft.chat.name}」的${dates}导出为 ${draft.format.toUpperCase()} 明文文件。${draft.mask ? "发言人使用代号，正文可能含个人信息。" : "将保留发言人信息。"}请确认有权处理这些记录。`,
        ))
      )
        return;
      if (instance !== revision) return;
      const { job_id } = await api("action/history-export", data);
      if (instance !== revision) return;
      clearTimeout(timer);
      showJob(
        { status: "running", id: job_id, progress: { phase: "preparing" } },
        instance,
      );
      await poll(instance, job_id);
    });
    showChoices();
    poll(instance);
  }

  async function poll(instance, id) {
    try {
      const job = await api(
        id ? "job?id=" + encodeURIComponent(id) : "history-job",
      );
      if (instance !== revision) return;
      showJob(job, instance);
      if (job.status !== "running") return;
    } catch (e) {
      if (instance !== revision) return;
      const status = $("#history-status");
      status.hidden = false;
      status.textContent = "暂时无法确认进度，正在重新连接…";
    }
    timer = setTimeout(() => poll(instance), 750);
  }

  function showJob(job, instance) {
    currentJob = job;
    const status = $("#history-status");
    status.hidden = !job.status;
    const running = job.status === "running";
    $("#history-form")
      .querySelectorAll("input, button, select")
      .forEach((el) => (el.disabled = running));
    refreshButton();
    if (!job.status) return;
    if (running) {
      const p = job.progress || {};
      const phases = {
        preparing: "准备本机资料",
        reading: "读取历史消息",
        writing: "按时间写入",
        verifying: "回读校验",
      };
      const reading = p.phase === "reading";
      const verifying = p.phase === "verifying";
      const count = verifying
        ? `已校验 ${number(p.verified)} / ${number(p.parts)} 卷 · 共 ${number(p.written)} 条`
        : reading
          ? `分片 ${number(p.shard)} / ${number(p.shards)} · 已读取 ${number(p.scanned)} 条`
          : p.total
            ? `已写入 ${number(p.written)} / ${number(p.total)} 条 · ${number(p.parts)} 卷`
            : "正在确认账号和会话";
      if (!$("#history-cancel")) {
        status.innerHTML =
          '<div class="row"><div class="grow"><strong id="history-phase"></strong><p id="history-count" class="muted"></p></div><button id="history-cancel">取消导出</button></div><progress aria-label="导出进度"></progress>';
        bind("history-cancel", async () => {
          const btn = $("#history-cancel");
          btn.disabled = true;
          try {
            await quietAction("history-cancel", { job_id: currentJob.id });
          } catch (e) {
            if (instance === revision && currentJob?.status === "running")
              btn.disabled = false;
          }
        });
        status.scrollIntoView({ block: "nearest" });
      }
      $("#history-phase").textContent = p.cancelling
        ? "正在取消并清理临时文件"
        : phases[p.phase] || "准备导出";
      $("#history-count").textContent = count;
      if (p.cancelling) $("#history-cancel").disabled = true;
      const progress = status.querySelector("progress");
      if (verifying && p.parts) {
        progress.max = p.parts;
        progress.value = p.verified || 0;
      } else if (p.total) {
        progress.max = p.total;
        progress.value = p.written || 0;
      } else progress.removeAttribute("value");
      return;
    }
    if (job.status === "completed") {
      const r = job.result;
      const native = window.webkit?.messageHandlers?.native;
      status.innerHTML = `<h2>已导出 ${number(r.messages)} 条 · ${number(r.parts)} 卷</h2>
      <p>${date(r.first)} 至 ${date(r.last)}</p>
      <p class="muted">已回读校验 · 合并重复 ${number(r.duplicates)} 条 · 类型占位 ${number(r.placeholders)} 条 · 发言人不明 ${number(r.unattributed)} 条${r.oversized ? " · 有 " + number(r.oversized) + " 卷为保留完整消息而超出目标大小" : ""}</p>
      <div class="row"><span class="grow history-path">${escape(r.directory)}</span>${native ? '<button id="history-reveal" class="primary">在访达中显示</button>' : ""}<button id="history-copy">复制路径</button></div>
      <p class="muted">按日期查找请打开 INDEX.txt。README.txt 里有分卷分析和汇总提示词。</p>`;
      bind("history-reveal", () =>
        native.postMessage({
          kind: "reveal-export",
          id: crypto.randomUUID(),
          directory: r.directory,
        }),
      );
      bind("history-copy", async () => {
        await navigator.clipboard.writeText(r.directory);
        if (instance === revision) notice("已复制导出路径。");
      });
    } else {
      status.innerHTML =
        job.status === "cancelled"
          ? "<strong>导出已取消，未发布新文件。</strong>"
          : `<div role="alert">${escape(job.error || "未能完成导出，请重试。")}</div>`;
    }
  }
  return { render, leave, refreshAccount };
})();

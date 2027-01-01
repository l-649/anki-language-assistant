"use strict";

function setupNarration() {
  const { $, requestJson, requireSuccess, showToast } = AppCommon;
  const panel = $("narration");
  const voice = $("narration-voice");
  const generate = $("narration-generate");
  const stop = $("narration-stop");
  const remove = $("narration-delete");
  const status = $("narration-status");
  const play = $("narration-play");
  const player = $("narration-player");
  const labels = { stella: "女声", tide: "男声" };
  let current = null;
  let dirty = false;
  let suspended = false;
  let mediaURL = null;
  let audioObjectURL = null;
  let audioRequest = null;
  let usePageRequest = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent)
    || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

  function disconnectPlayer() {
    audioRequest?.abort();
    audioRequest = null;
    if (player.hasAttribute("src")) {
      player.pause();
      player.removeAttribute("src");
      player.load();
    }
    if (audioObjectURL) {
      URL.revokeObjectURL(audioObjectURL);
      audioObjectURL = null;
    }
  }

  function setMedia(url) {
    if (url === mediaURL) return;
    disconnectPlayer();
    mediaURL = url;
  }

  function render() {
    const { data, action, error, stopping } = current;
    const take = data?.voices[voice.value];
    const ready = Boolean(take?.ready);
    const recording = action === "generate";
    const partial = !ready && take?.completed > 0;
    for (const option of voice.options) {
      const item = data?.voices[option.value];
      const suffix = item?.ready ? " · 已生成" : item?.completed ? " · 未完成" : "";
      option.textContent = labels[option.value] + suffix;
    }
    voice.disabled = Boolean(action);
    generate.hidden = ready || Boolean(action);
    generate.disabled = dirty || data?.total === 0;
    generate.textContent = !data ? "重试加载" : partial ? "继续生成" : "生成朗读音频";
    stop.hidden = !recording;
    stop.disabled = stopping;
    stop.textContent = stopping ? "本段完成后暂停" : "暂停生成";
    remove.hidden = (!ready && !partial) || recording;
    remove.disabled = Boolean(action) || dirty;
    remove.textContent = ready ? "删除音频" : "删除已生成片段";
    // Keep the playing position when a save only changes vocabulary markings.
    if (action !== "load" && !suspended) {
      setMedia(ready ? data.playback_urls?.[voice.value] ?? null : null);
    }
    const connected = player.hasAttribute("src");
    play.hidden = !ready || connected;
    play.disabled = suspended || action === "delete" || Boolean(audioRequest);
    play.textContent = audioRequest ? "正在加载音频…" : "播放朗读";
    player.hidden = !ready || !connected;
    panel.classList.toggle("has-audio", ready);

    let message = "";
    if (audioRequest) message = "正在加载朗读音频…";
    else if (action === "load") message = "正在检查朗读音频…";
    else if (action === "delete") message = "正在删除…";
    else if (recording) message = "正在生成第 " + Math.min(take.completed + 1, data.total) + " / " + data.total + " 段";
    else if (dirty) message = ready || partial
      ? "保存正文改动会清除旧音频，仅标词不受影响。" : "请先保存文档修改。";
    else if (!data?.total) message = "没有可朗读的正文。";
    else if (partial) message = "已完成 " + take.completed + " / " + data.total + " 段";
    else if (!ready) message = "使用 DeepSeek 合成阅读版全文，共 " + data.total + " 段。";
    status.textContent = error || message;
    status.classList.toggle("error", Boolean(error));
  }

  async function run(action) {
    const session = current;
    const voiceId = voice.value;
    session.action = action;
    session.error = "";
    session.stopping = false;
    render();
    const query = "?expected_saved_at=" + encodeURIComponent(session.savedAt);
    try {
      if (action === "load") {
        session.data = await requestJson(session.url + query, { cache: "no-store" });
        if (session !== current) return;
        const voices = session.data.voices;
        if (!voices[voiceId].ready) {
          voice.value = Object.keys(voices).find(id => voices[id].ready)
            || Object.keys(voices).find(id => voices[id].completed) || voiceId;
        }
      } else if (action === "delete") {
        setMedia(null);
        session.data = await requestJson(session.url + "/" + voiceId + query, { method: "DELETE" });
        if (session === current) showToast("已删除" + labels[voiceId] + "朗读音频", "success");
      } else {
        while (!session.stopping && !session.data.voices[voiceId].ready) {
          session.data = await requestJson(session.url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              voice_id: voiceId, expected_saved_at: session.savedAt, index: session.data.voices[voiceId].completed,
            }),
          });
          if (session !== current) return;
          render();
        }
      }
    } catch (error) {
      session.error = error.message;
    } finally {
      session.action = "";
      if (session === current) render();
    }
  }

  voice.addEventListener("change", () => {
    current.error = "";
    render();
  });
  generate.addEventListener("click", () => run(current.data ? "generate" : "load"));
  stop.addEventListener("click", () => {
    current.stopping = true;
    render();
  });
  remove.addEventListener("click", () => {
    if (window.confirm("删除这份文档的" + labels[voice.value] + "朗读音频？文档和标词将保留。")) {
      run("delete");
    }
  });
  function playSource(source, position = 0) {
    player.src = source;
    if (position > 0) {
      player.addEventListener("loadedmetadata", () => {
        if (player.getAttribute("src") === source) player.currentTime = Math.min(position, player.duration);
      }, { once: true });
    }
    player.play().catch((error) => {
      if (player.getAttribute("src") !== source || error.name === "AbortError") return;
      if (error.name === "NotAllowedError") {
        current.error = "音频已加载，请点击播放器的播放键。";
        render();
      } else {
        playbackFailed();
      }
    });
    render();
  }

  async function loadAudioThroughPage(position = 0) {
    if (audioRequest || suspended || !current?.data) return;
    const path = `${current.url}/${voice.value}/${current.data.version}.mp3`;
    const request = new AbortController();
    audioRequest = request;
    render();
    try {
      // Some mobile media stacks send neither the login header nor the playback
      // cookie on range requests. Fetch as the page, then play the MP3 locally.
      const response = await requireSuccess(await fetch(path, {
        credentials: "same-origin", signal: request.signal,
      }), "无法加载朗读音频，请检查网络或重新登录后重试。");
      const audio = await response.blob();
      if (audioRequest !== request) return;
      if (!audio.size || audio.type !== "audio/mpeg") throw new Error("朗读音频返回格式异常。");
      audioObjectURL = URL.createObjectURL(audio);
      audioRequest = null;
      playSource(audioObjectURL, position);
    } catch (error) {
      if (audioRequest !== request) return;
      audioRequest = null;
      current.error = error.message;
      render();
    }
  }

  function playbackFailed() {
    if (!current || !player.hasAttribute("src")) return;
    const position = player.currentTime;
    const wasLocal = Boolean(audioObjectURL);
    disconnectPlayer();
    if (!wasLocal && !suspended) {
      usePageRequest = true;
      loadAudioThroughPage(position);
    } else {
      current.error = "无法播放朗读音频，请重试。";
      render();
    }
  }

  player.addEventListener("error", () => {
    if (player.error) playbackFailed();
  });
  player.addEventListener("playing", () => {
    if (current?.error) {
      current.error = "";
      render();
    }
  });
  play.addEventListener("click", () => {
    if (suspended || audioRequest || !current?.data?.voices[voice.value]?.ready) return;
    current.error = "";
    if (usePageRequest || !mediaURL) loadAudioThroughPage();
    else playSource(mediaURL);
  });

  return {
    suspend() {
      suspended = true;
      if (current?.action === "generate") current.stopping = true;
      disconnectPlayer();
      mediaURL = null;
    },
    resume() {
      suspended = false;
      if (current) render();
    },
    sync(entry, unsaved, visible) {
      const changed = dirty !== unsaved;
      dirty = unsaved;
      panel.hidden = !visible || !entry?.savedAt;
      if (panel.hidden) player.pause();
      if (!entry?.savedAt) {
        current = null;
        setMedia(null);
        return;
      }
      if (current?.id !== entry.id || current.savedAt !== entry.savedAt) {
        if (current?.id !== entry.id) setMedia(null);
        if (audioRequest) disconnectPlayer();
        current = {
          id: entry.id, savedAt: entry.savedAt,
          url: "/api/video/library/" + encodeURIComponent(entry.id) + "/narration",
        };
        run("load");
      } else if (changed) {
        render();
      }
    },
  };
}

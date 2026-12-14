/* Minimal explicit controls for the existing /v1/telegram endpoint.
 * No timers, auto-pull, SDK, external calls, login, bot changes or HTML from input.
 * Source metadata is never guessed and access_hash is cleared after submission.
 */
(() => {
  "use strict";
  const el = (id) => document.getElementById(id);
  const form = el("tg-read-form");
  if (!form) return;
  const note = el("tg-read-note");
  let busy = false;
  const controls = [el("tg-read-save"), el("tg-read-pull")];
  function lock(value) {
    busy = value;
    controls.forEach((control) => { control.disabled = value; });
    // Revoke deliberately stays enabled while a pull is in progress.
  }
  async function post(payload) {
    return api("/v1/telegram", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }
  function date(id, required) {
    const raw = el(id).value;
    if (!raw) {
      if (required) throw new Error("Укажи начало периода.");
      return null;
    }
    const value = new Date(raw);
    if (!Number.isFinite(value.getTime())) throw new Error("Проверь дату.");
    return value.toISOString();
  }
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (busy) return;
    lock(true);
    try {
      const kind = el("tg-read-kind").value;
      if (!["broadcast", "megagroup", "chat"].includes(kind)) throw new Error("Нужен точный тип источника.");
      if (!el("tg-read-consent").checked) throw new Error("Отдельно разреши чтение этого источника.");
      const peer = { id: el("tg-read-id").value.trim(), title: el("tg-read-title").value.trim(),
        peer_type: kind === "chat" ? "chat" : "channel" };
      if (kind !== "chat") peer.access_hash = el("tg-read-hash").value.trim();
      if (!Number.isSafeInteger(telegramConsentGeneration)) throw new Error("Обнови состояние Telegram перед подтверждением.");
      const spec = { connection: "desktop_vault", expected_version: telegramPlanVersion, expected_generation: telegramConsentGeneration,
        consent_read: true, mode: el("tg-read-mode").value,
        start_utc: date("tg-read-start", true), end_utc: date("tg-read-end", false),
        rights: { read: true, retain: el("tg-read-retain").checked,
          infer: el("tg-read-infer").checked, external_model: el("tg-read-external").checked } };
      if (kind === "broadcast") {
        spec.peers = [{ ...peer, kind: "channel", broadcast: true }];
      } else {
        if (!el("tg-read-participants").checked || !el("tg-read-content").checked) {
          throw new Error("Группе нужны отдельные разрешения участников и на материал.");
        }
        spec.qualified_groups = [{ ...peer, kind: peer.peer_type, qualified: true,
          participants_ok: true, content_ok: true }];
      }
      const result = await post({ selection: spec });
      renderTelegram(result);
      el("tg-read-consent").checked = false;
      note.textContent = "Список и отдельные права сохранены. Ничего не прочитано. Для чтения нажми отдельную кнопку ниже.";
    } catch (error) {
      note.textContent = error.message;
    } finally {
      el("tg-read-hash").value = "";
      lock(false);
    }
  };
  el("tg-read-pull").onclick = async () => {
    if (busy) return;
    if (!Number.isSafeInteger(telegramPlanVersion) || telegramPlanVersion <= 0) { note.textContent = "Сначала сохрани список и отдельные разрешения."; return; }
    if (!Number.isSafeInteger(telegramConsentGeneration) || telegramConsentGeneration < 0) {
      note.textContent = "Обнови состояние Telegram перед чтением."; return;
    }
    lock(true);
    note.textContent = "Читаю только сохранённый список. Ожидание ограничено, повтор сам не запускается.";
    try {
      const result = await post({ pull: { confirm_read: true, expected_version: telegramPlanVersion,
        expected_generation: telegramConsentGeneration, max_posts: 200, budget_seconds: 30 } });
      if (result.telegram) renderTelegram(result.telegram);
      const saved = result.saved === null ? "исход записи нужно сверить перед повтором" : `сохранено ${result.saved || 0}`;
      note.textContent = `Чтение закончено: ${saved}. ${result.complete ? "Достигнута граница выбранного периода." : "Покрытие неполное; причина: " + (result.collection_reason || result.reason || "лимит или недоступный источник") + "."} Модель не вызывалась.`;
    } catch (error) {
      note.textContent = error.message + " Автоматического повтора нет.";
    } finally { lock(false); }
  };
  el("tg-read-revoke").onclick = async () => {
    try {
      const result = await post({ revoke: true });
      renderTelegram(result);
      note.textContent = "Разрешение читать отозвано. Ранее сохранённые тексты не удалялись.";
    } catch (error) { note.textContent = error.message; }
  };
})();

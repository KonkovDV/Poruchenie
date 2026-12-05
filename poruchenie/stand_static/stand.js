"use strict";

// Текст посетителя и модели выводится только через textContent: разметка из чата не исполняется.
const $ = (id) => document.getElementById(id);
const WHO = {
  buyer: "Покупатель",
  model: "Агент · модель",
  rules: "Агент · правила",
  code: "Агент · код",
  revoke: "Агент · словарь отказа",
  watch: "Агент · наблюдение за оплатой",
};
let visit = null;
let busy = false;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function button(label, className, onClick) {
  const node = el("button", className, label);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

async function api(path, body) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || String(response.status));
  return data;
}

function renderChat(steps) {
  const chat = $("chat");
  const notes = $("notes");
  chat.replaceChildren();
  notes.replaceChildren();
  steps.forEach((step, index) => {
    step.bubbles.forEach((bubble) => {
      const side = bubble.who === "buyer" ? "buyer" : "agent";
      const node = el("div", `bubble ${side}${bubble.event ? " event" : ""}`);
      if (!bubble.event) node.append(el("div", "who", WHO[bubble.who] || bubble.who));
      node.append(el("div", "text", bubble.text));
      if (bubble.card) {
        node.append(el("pre", "card", bubble.card));
        if (bubble.caption) node.append(el("div", "caption", bubble.caption));
      }
      if (bubble.meta) node.append(el("div", "meta", bubble.meta));
      chat.append(node);
    });
    step.notes.forEach((note) => {
      const item = el("li", "", note);
      item.value = index + 1;
      notes.append(item);
    });
  });
  chat.scrollTop = chat.scrollHeight;
}

function render(data) {
  renderChat(data.steps);
  const buttons = $("buttons");
  buttons.replaceChildren();
  data.buttons.forEach((label) => {
    buttons.append(button(label, "press", () => act("/api/press", { button: label })));
  });
  if (data.can_pay) {
    buttons.append(button("Оплатить тестовой картой", "pay", () => act("/api/pay", {})));
  }
  const journal = $("journal");
  journal.replaceChildren(...data.owner.map((line) => el("li", "", line)));
  const limit = data.limit_left ? `, на модель сегодня осталось ${data.limit_left}` : "";
  const who = data.model ? `модель подключена${limit}` : "разговор ведут правила, без модели";
  $("status").textContent = `${who}; ходов осталось: ${data.actions_left}.`;
  const hints = $("hints");
  hints.replaceChildren(
    ...data.hints.map((hint) =>
      button(hint, "hint", () => {
        $("text").value = hint;
        $("text").focus();
      }),
    ),
  );
}

async function act(path, body) {
  if (busy || !visit) return;
  busy = true;
  document.body.classList.add("busy");
  try {
    render(await api(path, { id: visit, ...body }));
  } catch (error) {
    $("status").textContent = `Не вышло: ${error.message}`;
  } finally {
    busy = false;
    document.body.classList.remove("busy");
  }
}

async function start() {
  try {
    const data = await api("/api/session");
    visit = data.id;
    render(data);
  } catch (error) {
    $("status").textContent = `Стенд не ответил: ${error.message}`;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  $("say").addEventListener("submit", (event) => {
    event.preventDefault();
    const text = $("text").value.trim();
    if (!text) return;
    $("text").value = "";
    act("/api/say", { text });
  });
  $("restart").addEventListener("click", start);
  document.querySelectorAll("[data-show]").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.body.dataset.tab = tab.dataset.show;
    });
  });
  start();
});

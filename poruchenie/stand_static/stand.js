"use strict";

// Текст посетителя и модели выводится только через textContent: разметка из чата не исполняется.
//
// Транспорт стенда — сервер `python -m poruchenie stand` (HTTP) или Python в браузере (Pyodide) на
// статическом сайте. Сайт собирает scripts/build_site.py: в заголовок страницы он кладёт адрес Pyodide,
// список пакетов и архив с пакетом «Поручения». Оба транспорта приходят в одну функцию stand.answer:
// те же методы Stand, те же ответы и те же ошибки.
const $ = (id) => document.getElementById(id);
const WHO = {
  buyer: "Покупатель",
  model: "Бот · модель",
  rules: "Бот · правила",
  code: "Бот · программа",
  revoke: "Бот · словарь отказа",
  watch: "Бот · проверка оплаты",
};
// Куда распаковать архив: пакет poruchenie и папка data/ рядом с ним, как в репозитории.
const APP = "/home/pyodide/app";
// Доли файлов Pyodide в загрузке около 9 МБ — только для полосы загрузки; остальные файлы — по 1.
const SHARES = [
  ["pyodide.asm.wasm", 40],
  ["python_stdlib.zip", 29],
  ["cryptography", 25],
];
let visit = null;
let busy = false;
let call = null;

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

function meta(name) {
  const node = document.querySelector(`meta[name="${name}"]`);
  return node ? node.content : "";
}

// Сервер стенда: действие — POST с телом JSON на /api/…, ответ — JSON.
function viaHttp() {
  return async (path, body) => {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || String(response.status));
    return data;
  };
}

// Статический сайт: тот же путь и то же тело уходят в stand.browser_call внутри Pyodide.
function viaPyodide(indexURL) {
  const packages = meta("poruchenie-packages").split(" ").filter(Boolean);
  const ready = boot(indexURL, packages, meta("poruchenie-bundle"));
  return async (path, body) => {
    const answer = await ready;
    let reply;
    try {
      reply = JSON.parse(answer(path, JSON.stringify(body)));
    } catch (error) {
      console.error(error);
      throw new Error("Python в браузере сломался на этом действии. Подробности в консоли.");
    }
    if (reply.status !== 200) throw new Error(reply.data.error || String(reply.status));
    return reply.data;
  };
}

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const script = document.createElement("script");
    script.src = src;
    script.crossOrigin = "anonymous";
    script.addEventListener("load", resolve);
    script.addEventListener("error", () => reject(new Error(`не загрузился ${src}`)));
    document.head.append(script);
  });
}

// Дать браузеру нарисовать полосу до шага на Python, который держит страницу.
function nextFrame() {
  return new Promise((resolve) => {
    requestAnimationFrame(() => setTimeout(resolve, 0));
    setTimeout(resolve, 100);
  });
}

// Каждый скачанный файл Pyodide двигает полосу на свою долю.
function watchFiles(prefix, onShare) {
  if (typeof PerformanceObserver === "undefined") return () => {};
  const seen = new Set();
  const observer = new PerformanceObserver((list) => {
    list.getEntries().forEach((entry) => {
      if (!entry.name.startsWith(prefix) || seen.has(entry.name)) return;
      seen.add(entry.name);
      const file = entry.name.slice(prefix.length);
      const share = SHARES.find(([name]) => file.startsWith(name));
      onShare(share ? share[1] : 1);
    });
  });
  try {
    observer.observe({ type: "resource", buffered: true });
  } catch {
    return () => {};
  }
  return () => observer.disconnect();
}

async function boot(indexURL, packages, bundle) {
  const panel = $("boot");
  const started = Date.now();
  let message = "";
  const show = () => {
    const seconds = Math.round((Date.now() - started) / 1000);
    $("boot-text").textContent = seconds > 0 ? `${message} ${seconds}\u00a0с` : message;
  };
  const step = (value, text) => {
    $("boot-bar").value = value;
    message = text;
    show();
  };
  panel.hidden = false;
  $("offline").hidden = false;
  $("status").textContent = "Стенд запускается в браузере.";
  const timer = setInterval(show, 1000);
  try {
    if (typeof WebAssembly !== "object") throw new Error("браузер не поддерживает WebAssembly");
    const archive = fetch(bundle).then((response) => {
      if (!response.ok) throw new Error(`архив стенда не загрузился: ${response.status}`);
      return response.arrayBuffer();
    });
    step(2, "Загружаем Python для браузера…");
    await loadScript(`${indexURL}pyodide.js`);
    step(5, "Загружаем Python и пакеты, около 9 МБ. Это один раз, потом возьмём из кэша браузера…");
    let loaded = 0;
    const stop = watchFiles(indexURL, (share) => {
      loaded = Math.min(loaded + share, 100);
      $("boot-bar").value = 5 + loaded * 0.8;
    });
    const pyodide = await loadPyodide({ indexURL, packages });
    stop();
    step(85, "Распаковываем программу «Поручения» и данные магазина…");
    pyodide.unpackArchive(await archive, "zip", { extractDir: APP });
    step(92, "Открываем разговор…");
    await nextFrame();
    const answer = pyodide.runPython(
      `import sys\nsys.path.insert(0, "${APP}")\nfrom poruchenie.stand import browser_call\nbrowser_call()`,
    );
    panel.hidden = true;
    return answer;
  } catch (error) {
    panel.classList.add("failed");
    message =
      `Python в браузере не запустился: ${error.message}. Обновите страницу. Если не поможет, стенд ` +
      "запускается у себя: python -m poruchenie stand.";
    $("boot-text").textContent = message;
    throw error;
  } finally {
    clearInterval(timer);
  }
}

function problem(text) {
  const node = $("problem");
  node.textContent = text;
  node.hidden = !text;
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
    render(await call(path, { id: visit, ...body }));
    problem("");
  } catch (error) {
    problem(`Не получилось: ${error.message}`);
  } finally {
    busy = false;
    document.body.classList.remove("busy");
  }
}

async function start() {
  try {
    const data = await call("/api/session", {});
    visit = data.id;
    render(data);
    problem("");
  } catch (error) {
    $("status").textContent = `Стенд не ответил: ${error.message}`;
    if (!$("boot").classList.contains("failed")) problem(`Стенд не ответил: ${error.message}`);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const pyodide = meta("poruchenie-pyodide");
  call = pyodide ? viaPyodide(pyodide) : viaHttp();
  $("say").addEventListener("submit", (event) => {
    event.preventDefault();
    const text = $("text").value.trim();
    if (!text) return;
    if (!visit) {
      problem("Стенд ещё запускается. Напишите, когда появится приветствие.");
      return;
    }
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

const PAGE_SIZE = 12;

const modeDetails = {
  recent: { endpoint: "stories", kicker: "Fluxo de noticias", title: "Noticias recentes" },
  trend: { endpoint: "trends", kicker: "Sinais relevantes", title: "Em alta agora" },
  rising: { endpoint: "rising", kicker: "Movimento acelerando", title: "Crescendo agora" },
};

const statusLabels = {
  new: "Novo",
  stable: "Estavel",
  rising: "Crescendo",
  trending: "Em alta",
  cooling: "Perdendo ritmo",
};

const state = {
  mode: "recent",
  topic: "",
  query: "",
  nextCursor: null,
  requestNumber: 0,
};

const grid = document.querySelector("#news-grid");
const emptyState = document.querySelector("#empty-state");
const errorState = document.querySelector("#error-state");
const loadMoreButton = document.querySelector("#load-more-button");
const resultKicker = document.querySelector("#result-kicker");
const resultsTitle = document.querySelector("#results-title");
const resultsCount = document.querySelector("#results-count");
const searchForm = document.querySelector("#search-form");
const searchInput = document.querySelector("#search-input");
const topicSelect = document.querySelector("#topic-select");
const refreshButton = document.querySelector("#refresh-button");
const streamStatus = document.querySelector("#stream-status");
const dialog = document.querySelector("#story-dialog");
const dialogTitle = document.querySelector("#dialog-title");
const dialogKicker = document.querySelector("#dialog-kicker");
const dialogSummary = document.querySelector("#dialog-summary");
const dialogMetadata = document.querySelector("#dialog-metadata");
const relatedItems = document.querySelector("#related-items");

function createElement(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

function icon(name) {
  const element = document.createElement("i");
  element.dataset.lucide = name;
  element.setAttribute("aria-hidden", "true");
  return element;
}

function renderIcons() {
  if (!window.lucide) return;
  window.lucide.createIcons({ attrs: { "aria-hidden": "true" } });
  document.querySelectorAll("[data-icon-fallback]").forEach((element) => {
    element.hidden = true;
  });
}

function formatCount(value) {
  return new Intl.NumberFormat("pt-BR", { notation: "compact", maximumFractionDigits: 1 }).format(value);
}

function relativeTime(value) {
  const date = new Date(value);
  const difference = date.getTime() - Date.now();
  const absoluteSeconds = Math.abs(difference / 1000);
  const formatter = new Intl.RelativeTimeFormat("pt-BR", { numeric: "auto" });

  if (absoluteSeconds < 60) return formatter.format(Math.round(difference / 1000), "second");
  if (absoluteSeconds < 3600) return formatter.format(Math.round(difference / 60000), "minute");
  if (absoluteSeconds < 86400) return formatter.format(Math.round(difference / 3600000), "hour");
  return formatter.format(Math.round(difference / 86400000), "day");
}

function isSafeHttpUrl(value) {
  try {
    const url = new URL(value);
    return url.protocol === "https:" || url.protocol === "http:";
  } catch {
    return false;
  }
}

function setStreamStatus(label, className) {
  streamStatus.textContent = label;
  streamStatus.className = `stream-status ${className}`;
}

function setMode(mode) {
  state.mode = mode;
  state.query = "";
  state.topic = topicSelect.value;
  searchInput.value = "";
  state.nextCursor = null;

  document.querySelectorAll("[data-mode]").forEach((button) => {
    const isActive = button.dataset.mode === mode;
    button.classList.toggle("is-active", isActive);
    button.setAttribute("aria-pressed", String(isActive));
  });
  syncFilterState();
  void loadStories();
}

function syncFilterState() {
  const isSearching = state.query.length > 0;
  topicSelect.disabled = isSearching;
  if (isSearching) topicSelect.title = "A busca consulta todas as noticias coletadas";
  else topicSelect.removeAttribute("title");
}

function endpointForCurrentView(cursor) {
  const params = new URLSearchParams({ limit: String(PAGE_SIZE) });
  if (cursor) params.set("cursor", cursor);

  if (state.query) {
    params.set("q", state.query);
    return `/v1/search?${params}`;
  }

  if (state.topic) params.set("topic", state.topic);
  return `/v1/${modeDetails[state.mode].endpoint}?${params}`;
}

function renderSkeletons() {
  grid.replaceChildren(...Array.from({ length: 6 }, () => createElement("div", "skeleton")));
  grid.setAttribute("aria-busy", "true");
  emptyState.hidden = true;
  errorState.hidden = true;
}

function clearResultStates() {
  grid.setAttribute("aria-busy", "false");
  emptyState.hidden = true;
  errorState.hidden = true;
}

function renderTopicTags(topics) {
  const list = createElement("span", "topic-list");
  if (!topics.length) {
    list.append(createElement("span", "topic-tag is-empty", "Sem tema"));
    return list;
  }
  topics.slice(0, 2).forEach((topic) => list.append(createElement("span", "topic-tag", topic.name)));
  return list;
}

function renderStory(story) {
  const card = createElement("button", "story-card");
  card.type = "button";
  card.setAttribute("aria-label", `Abrir noticia: ${story.title}`);
  card.addEventListener("click", () => void openStory(story.id));

  card.append(renderTopicTags(story.topics));
  card.append(createElement("span", "story-title", story.title));

  const metadata = createElement("span", "story-meta");
  const source = createElement("span");
  source.append(icon("radio-tower"), document.createTextNode(`${story.sources_count} fontes`));
  const activity = createElement("span");
  activity.append(icon("clock-3"), document.createTextNode(relativeTime(story.last_seen)));
  metadata.append(source, activity);
  card.append(metadata);

  const footer = createElement("span", "story-footer");
  const storyStatus = createElement("span", `story-status status-${story.status}`, statusLabels[story.status] ?? story.status);
  const score = createElement("span", "story-score", `sinal ${Math.round(story.trend_score)}`);
  footer.append(storyStatus, score);
  card.append(footer);
  return card;
}

function updateHeading(count, append) {
  if (state.query) {
    resultKicker.textContent = "Resultado de busca";
    resultsTitle.textContent = `Busca por “${state.query}”`;
  } else {
    const detail = modeDetails[state.mode];
    const selectedTopic = topicSelect.selectedOptions[0];
    resultKicker.textContent = state.topic ? `Tema: ${selectedTopic ? selectedTopic.textContent : ""}` : detail.kicker;
    resultsTitle.textContent = detail.title;
  }
  resultsCount.textContent = `${append ? grid.children.length : count} noticias exibidas`;
}

function renderStories(stories, append) {
  clearResultStates();
  if (!append) grid.replaceChildren();
  if (stories.length === 0 && !append) {
    emptyState.hidden = false;
    resultsCount.textContent = "0 noticias exibidas";
    return;
  }
  grid.append(...stories.map(renderStory));
  updateHeading(stories.length, append);
  renderIcons();
}

async function loadStories({ append = false } = {}) {
  const cursor = append ? state.nextCursor : null;
  if (append && !cursor) return;
  const requestNumber = ++state.requestNumber;
  if (!append) renderSkeletons();
  loadMoreButton.disabled = true;

  try {
    const response = await fetch(endpointForCurrentView(cursor), { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(`Request failed with ${response.status}`);
    const page = await response.json();
    if (requestNumber !== state.requestNumber) return;
    state.nextCursor = page.next_cursor;
    renderStories(page.items, append);
    loadMoreButton.hidden = !state.nextCursor;
    loadMoreButton.disabled = false;
  } catch {
    if (requestNumber !== state.requestNumber) return;
    grid.replaceChildren();
    grid.setAttribute("aria-busy", "false");
    emptyState.hidden = true;
    errorState.hidden = false;
    loadMoreButton.hidden = true;
  }
}

function appendMetadata(label, value) {
  dialogMetadata.append(createElement("span", "topic-tag", `${label}: ${value}`));
}

function renderRelatedItem(item) {
  const container = createElement("article", "source-item");
  const heading = createElement("div", "source-heading");
  const sourceName = createElement("span", "source-name", item.source.name);
  const target = isSafeHttpUrl(item.url) ? document.createElement("a") : createElement("span", "source-link is-unavailable");
  target.classList.add("source-link");
  target.append(document.createTextNode(item.title));
  if (target instanceof HTMLAnchorElement) {
    target.href = item.url;
    target.target = "_blank";
    target.rel = "noopener noreferrer";
    target.append(icon("external-link"));
  }
  heading.append(sourceName, target);

  const stats = createElement("div", "source-stats");
  if (item.author) stats.append(createElement("span", "", item.author));
  stats.append(createElement("span", "", relativeTime(item.published_at)));
  if (item.comments !== null) {
    const comments = createElement("span");
    comments.append(icon("message-square"), document.createTextNode(formatCount(item.comments)));
    stats.append(comments);
  }
  if (item.score !== null) {
    const score = createElement("span");
    score.append(icon("arrow-up"), document.createTextNode(formatCount(item.score)));
    stats.append(score);
  }
  container.append(heading, stats);
  return container;
}

function renderDialogLoading() {
  dialogKicker.textContent = "Noticia agrupada";
  dialogTitle.textContent = "Carregando noticia...";
  dialogSummary.hidden = true;
  dialogMetadata.replaceChildren();
  relatedItems.replaceChildren(createElement("div", "skeleton"));
}

function renderStoryDetail(story) {
  dialogKicker.textContent = `${story.sources_count} fontes acompanham este assunto`;
  dialogTitle.textContent = story.title;
  dialogSummary.hidden = !story.summary;
  dialogSummary.textContent = story.summary ?? "";
  dialogMetadata.replaceChildren();
  story.topics.forEach((topic) => appendMetadata("Tema", topic.name));
  appendMetadata("Sinal", Math.round(story.trend_score));
  appendMetadata("Fontes", story.sources_count);
  relatedItems.replaceChildren(...story.related_items.map(renderRelatedItem));
  if (story.related_items_truncated) {
    relatedItems.append(createElement("p", "source-stats", "Outros itens relacionados nao foram exibidos."));
  }
  renderIcons();
}

async function openStory(storyId) {
  renderDialogLoading();
  if (!dialog.open) dialog.showModal();
  try {
    const response = await fetch(`/v1/stories/${encodeURIComponent(storyId)}`, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(`Request failed with ${response.status}`);
    renderStoryDetail(await response.json());
  } catch {
    dialogTitle.textContent = "Esta noticia nao esta disponivel agora.";
    dialogSummary.hidden = false;
    dialogSummary.textContent = "Tente atualizar a lista e abrir novamente.";
    relatedItems.replaceChildren();
  }
}

async function loadTopics() {
  try {
    const response = await fetch("/v1/topics", { headers: { Accept: "application/json" } });
    if (!response.ok) return;
    const topics = await response.json();
    topics.forEach((topic) => {
      const option = createElement("option", "", topic.name);
      option.value = topic.slug;
      topicSelect.append(option);
    });
  } catch {
    // The news list remains usable when topic metadata is temporarily unavailable.
  }
}

function connectLiveStream() {
  if (!("EventSource" in window)) {
    setStreamStatus("Atualizacao manual", "");
    return;
  }
  const stream = new EventSource("/v1/stream");
  stream.addEventListener("open", () => setStreamStatus("Ao vivo", "is-live"));
  stream.addEventListener("error", () => setStreamStatus("Reconectando", ""));
  ["story.created", "story.updated", "trend.rising", "trend.trending", "trend.cooling"].forEach((eventName) => {
    stream.addEventListener(eventName, () => setStreamStatus("Novidades", "is-pending"));
  });
}

document.querySelectorAll("[data-mode]").forEach((button) => {
  button.addEventListener("click", () => setMode(button.dataset.mode));
});

searchForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const query = searchInput.value.trim();
  if (query.length === 1) {
    searchInput.setCustomValidity("Use pelo menos dois caracteres para buscar.");
    searchInput.reportValidity();
    return;
  }
  searchInput.setCustomValidity("");
  state.query = query;
  state.topic = "";
  topicSelect.value = "";
  state.nextCursor = null;
  syncFilterState();
  void loadStories();
});

searchInput.addEventListener("input", () => searchInput.setCustomValidity(""));
topicSelect.addEventListener("change", () => {
  state.topic = topicSelect.value;
  state.nextCursor = null;
  void loadStories();
});
refreshButton.addEventListener("click", () => {
  state.nextCursor = null;
  setStreamStatus("Atualizando", "");
  void loadStories();
});
loadMoreButton.addEventListener("click", () => void loadStories({ append: true }));
document.querySelector("#retry-button").addEventListener("click", () => void loadStories());
document.querySelector("#close-dialog").addEventListener("click", () => dialog.close());

loadTopics();
renderIcons();
connectLiveStream();
void loadStories();

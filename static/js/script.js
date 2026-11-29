"use strict";

const form = document.querySelector("#expense-form");
const amountInput = document.querySelector("#amount");
const categorySelect = document.querySelector("#category");
const dateInput = document.querySelector("#expense-date");
const descriptionInput = document.querySelector("#description");
const submitButton = document.querySelector("#submit-button");
const cancelEditButton = document.querySelector("#cancel-edit");
const formTitle = document.querySelector("#form-title");
const expenseList = document.querySelector("#expense-list");
const categoryBreakdown = document.querySelector("#category-breakdown");
const toastRegion = document.querySelector("#toast-region");

let editingExpenseId = null;
let categories = [];
let expenses = [];

const currencyFormatter = new Intl.NumberFormat("en-IN", {
  style: "currency",
  currency: "INR",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function formatCurrency(value) {
  return currencyFormatter.format(value);
}

function getLocalDateValue() {
  const today = new Date();
  const year = today.getFullYear();
  const month = String(today.getMonth() + 1).padStart(2, "0");
  const day = String(today.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function showToast(message, isError = false) {
  const toast = document.createElement("div");
  toast.className = isError ? "toast toast-error" : "toast";
  toast.textContent = message;
  toastRegion.append(toast);
  window.setTimeout(() => toast.remove(), 3600);
}

async function requestJson(url, options = {}) {
  let response;
  try {
    const headers = new Headers(options.headers || {});
    headers.set("Accept", "application/json");
    if (["POST", "PUT", "PATCH", "DELETE"].includes((options.method || "GET").toUpperCase())) {
      headers.set(
        "X-CSRFToken",
        document.querySelector('meta[name="csrf-token"]').content,
      );
    }
    response = await fetch(url, {
      ...options,
      headers,
    });
  } catch {
    throw new Error("Unable to reach the server. Check your connection and try again.");
  }

  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error("The server returned an invalid response.");
  }

  if (!response.ok) {
    throw new Error(payload.error || "Something went wrong. Please try again.");
  }
  return payload;
}

async function loadCategories() {
  const payload = await requestJson("/api/categories");
  categories = payload.categories;
  categorySelect.replaceChildren(new Option("Choose a category", "", true, true));
  categorySelect.options[0].disabled = true;

  for (const category of categories) {
    const option = new Option(
      `${category.icon ? `${category.icon} ` : ""}${category.name}`,
      String(category.id),
    );
    categorySelect.add(option);
  }
}

async function loadExpenses() {
  const payload = await requestJson("/api/expenses");
  expenses = payload.expenses;
  renderExpenses();
}

async function loadSummary() {
  const payload = await requestJson("/api/summary");
  document.querySelector("#month-total").textContent = formatCurrency(payload.total);
  const monthDate = new Date(`${payload.month}-02T12:00:00`);
  document.querySelector("#current-month").textContent = monthDate.toLocaleDateString(
    "en-IN",
    { month: "long", year: "numeric" },
  );
  renderCategoryBreakdown(payload.categories, payload.total);
}

function renderCategoryBreakdown(categoryTotals, monthTotal) {
  const nonEmptyCategories = categoryTotals.filter((category) => category.total > 0);
  document.querySelector("#category-count").textContent =
    `${nonEmptyCategories.length} ${nonEmptyCategories.length === 1 ? "category" : "categories"}`;
  categoryBreakdown.replaceChildren();

  if (nonEmptyCategories.length === 0) {
    const message = document.createElement("p");
    message.className = "muted-message";
    message.textContent = "No spending yet this month. Add your first expense to get started.";
    categoryBreakdown.append(message);
    return;
  }

  for (const category of nonEmptyCategories) {
    const row = document.createElement("div");
    row.className = "category-row";

    const meta = document.createElement("div");
    meta.className = "category-meta";

    const name = document.createElement("span");
    name.className = "category-name";
    name.textContent = `${category.icon ? `${category.icon} ` : ""}${category.name}`;

    const value = document.createElement("span");
    value.className = "category-value";
    value.textContent = formatCurrency(category.total);
    meta.append(name, value);

    const track = document.createElement("div");
    track.className = "progress-track";
    track.setAttribute("role", "progressbar");
    track.setAttribute("aria-label", `${category.name} spending`);
    track.setAttribute("aria-valuemin", "0");
    track.setAttribute("aria-valuemax", "100");
    const percentage = monthTotal > 0 ? (category.total / monthTotal) * 100 : 0;
    track.setAttribute("aria-valuenow", String(Math.round(percentage)));

    const fill = document.createElement("div");
    fill.className = "progress-fill";
    fill.style.width = `${Math.min(percentage, 100)}%`;
    track.append(fill);
    row.append(meta, track);
    categoryBreakdown.append(row);
  }
}

function renderExpenses() {
  expenseList.replaceChildren();
  document.querySelector("#expense-count").textContent =
    `${expenses.length} ${expenses.length === 1 ? "entry" : "entries"}`;

  if (expenses.length === 0) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.className = "table-message";
    cell.colSpan = 5;
    cell.textContent = "No expenses yet. Add one using the form to get started.";
    row.append(cell);
    expenseList.append(row);
    return;
  }

  for (const expense of expenses) {
    const row = document.createElement("tr");

    const descriptionCell = document.createElement("td");
    const description = document.createElement("span");
    description.className = "expense-description";
    description.textContent = expense.description || "Expense";
    description.title = expense.description || "Expense";
    descriptionCell.append(description);

    const categoryCell = document.createElement("td");
    const category = document.createElement("span");
    category.className = "expense-category";
    category.textContent = `${expense.category_icon ? `${expense.category_icon} ` : ""}${expense.category}`;
    categoryCell.append(category);

    const dateCell = document.createElement("td");
    dateCell.textContent = formatDate(expense.date);

    const amountCell = document.createElement("td");
    amountCell.className = "expense-amount";
    amountCell.textContent = formatCurrency(expense.amount);

    const actionsCell = document.createElement("td");
    actionsCell.className = "actions-cell";
    const actions = document.createElement("span");
    actions.className = "row-actions";

    const editButton = document.createElement("button");
    editButton.className = "action-button";
    editButton.type = "button";
    editButton.dataset.action = "edit";
    editButton.dataset.id = String(expense.id);
    editButton.setAttribute("aria-label", `Edit ${expense.description || "expense"}`);
    editButton.title = "Edit expense";
    editButton.textContent = "✎";

    const deleteButton = document.createElement("button");
    deleteButton.className = "action-button action-delete";
    deleteButton.type = "button";
    deleteButton.dataset.action = "delete";
    deleteButton.dataset.id = String(expense.id);
    deleteButton.setAttribute("aria-label", `Delete ${expense.description || "expense"}`);
    deleteButton.title = "Delete expense";
    deleteButton.textContent = "×";

    actions.append(editButton, deleteButton);
    actionsCell.append(actions);
    row.append(descriptionCell, categoryCell, dateCell, amountCell, actionsCell);
    expenseList.append(row);
  }
}

function formatDate(value) {
  const parsedDate = new Date(`${value}T12:00:00`);
  return parsedDate.toLocaleDateString("en-IN", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

function resetForm() {
  form.reset();
  editingExpenseId = null;
  formTitle.textContent = "Add an expense";
  submitButton.innerHTML = 'Add expense <span aria-hidden="true">→</span>';
  cancelEditButton.classList.add("is-hidden");
  dateInput.value = getLocalDateValue();
}

function startEditing(expense) {
  editingExpenseId = expense.id;
  amountInput.value = String(expense.amount);
  categorySelect.value = String(expense.category_id);
  dateInput.value = expense.date;
  descriptionInput.value = expense.description || "";
  formTitle.textContent = "Edit expense";
  submitButton.textContent = "Save changes";
  cancelEditButton.classList.remove("is-hidden");
  form.scrollIntoView({ behavior: "smooth", block: "center" });
  amountInput.focus({ preventScroll: true });
}

async function refreshDashboard() {
  await Promise.all([loadExpenses(), loadSummary()]);
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!form.reportValidity()) return;

  const payload = {
    amount: Number(amountInput.value),
    category_id: Number(categorySelect.value),
    date: dateInput.value,
    description: descriptionInput.value.trim(),
  };
  const isEditing = editingExpenseId !== null;
  const url = isEditing ? `/api/expenses/${editingExpenseId}` : "/api/expenses";

  submitButton.disabled = true;
  try {
    await requestJson(url, {
      method: isEditing ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    resetForm();
    await refreshDashboard();
    showToast(isEditing ? "Expense updated successfully." : "Expense added successfully.");
  } catch (error) {
    showToast(error.message, true);
  } finally {
    submitButton.disabled = false;
  }
});

cancelEditButton.addEventListener("click", resetForm);

expenseList.addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-action]");
  if (!button) return;

  const expense = expenses.find((item) => item.id === Number(button.dataset.id));
  if (!expense) {
    showToast("That expense could not be found. Refresh and try again.", true);
    return;
  }

  if (button.dataset.action === "edit") {
    startEditing(expense);
    return;
  }

  if (button.dataset.action === "delete") {
    const label = expense.description ? `“${expense.description}”` : "this expense";
    if (!window.confirm(`Delete ${label}? This action cannot be undone.`)) return;

    button.disabled = true;
    try {
      await requestJson(`/api/expenses/${expense.id}`, { method: "DELETE" });
      if (editingExpenseId === expense.id) resetForm();
      await refreshDashboard();
      showToast("Expense deleted.");
    } catch (error) {
      showToast(error.message, true);
      button.disabled = false;
    }
  }
});

async function initialize() {
  dateInput.value = getLocalDateValue();
  const results = await Promise.allSettled([loadCategories(), loadExpenses(), loadSummary()]);
  const failed = results.filter((result) => result.status === "rejected");

  if (failed.length > 0) {
    for (const result of failed) {
      if (result.status === "rejected") showToast(result.reason.message, true);
    }
  }
}

initialize();

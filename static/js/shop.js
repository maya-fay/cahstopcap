// Shared storefront helpers: cart (kept in localStorage), prices, images
// and the "added to cart" toast. Loaded in <head> on every shop page (after
// escape.js), so the broken-image fallback below catches every image.

// Prices are shown in this currency on every page. Change it here only.
const SHOP_CURRENCY = 'USD';
const MAX_QUANTITY_PER_ITEM = 10; // matches MAX_QUANTITY_PER_ITEM in main.py
const PLACEHOLDER_IMAGE = '/static/assets/placeholder.svg';

// $30 for whole amounts, $22.50 otherwise (same as format_money in main.py).
function formatPrice(amount) {
  const value = Number(amount);
  const cents = Number.isInteger(value) ? 0 : 2;
  return value.toLocaleString('en-US', {
    style: 'currency',
    currency: SHOP_CURRENCY,
    minimumFractionDigits: cents,
    maximumFractionDigits: cents,
  });
}

function resolveImagePath(url) {
  if (!url) return PLACEHOLDER_IMAGE;
  if (url.startsWith('http') || url.startsWith('/')) return url;
  return '/' + url;
}

// Any image that fails to load (deleted file, bad link) shows the
// placeholder instead of a broken-image icon.
document.addEventListener('error', (e) => {
  const img = e.target;
  if (img.tagName === 'IMG' && !img.dataset.fallback) {
    img.dataset.fallback = '1';
    img.src = PLACEHOLDER_IMAGE;
  }
}, true);

// ── Cart ────────────────────────────────────────────────────────────
function getCart() {
  try {
    const cart = JSON.parse(localStorage.getItem('cart') || '{}');
    return cart && typeof cart === 'object' ? cart : {};
  } catch {
    return {}; // a corrupted value shouldn't break every page
  }
}

function cartCount(cart) {
  return Object.values(cart).reduce((sum, qty) => sum + (Number(qty) || 0), 0);
}

function updateCartBadge(cart = getCart()) {
  const count = cartCount(cart);
  document.querySelectorAll('.cart-count-badge').forEach(el => { el.textContent = count; });
}

function saveCart(cart) {
  localStorage.setItem('cart', JSON.stringify(cart));
  updateCartBadge(cart);
}

// Returns 'capped' when the stock (or the per-hat limit) stopped the
// quantity from going up, otherwise 'added'.
function addToCart(hatId, stockQuantity) {
  const cart = getCart();
  const limit = Math.min(stockQuantity, MAX_QUANTITY_PER_ITEM);
  const nextQty = (cart[hatId] || 0) + 1;
  cart[hatId] = Math.min(nextQty, limit);
  saveCart(cart);
  return nextQty > limit ? 'capped' : 'added';
}

// Wires an "Add to Cart" button and shows the matching toast.
function bindAddToCart(button, hat) {
  button.addEventListener('click', () => {
    if (addToCart(hat.id, hat.stock_quantity) === 'capped') {
      const limit = Math.min(hat.stock_quantity, MAX_QUANTITY_PER_ITEM);
      showToast(`You can add up to ${limit} of "${hat.name}"`);
    } else {
      showToast(`${hat.name} added to cart`);
    }
  });
}

// ── Hat cards (home page and showroom) ──────────────────────────────
function createHatCard(hat) {
  const card = document.createElement('div');
  const outOfStock = hat.stock_quantity <= 0;
  card.className = 'hat-card' + (outOfStock ? ' out-of-stock' : '');

  card.innerHTML = `
    <div class="hat-card-image">
      <img src="${escapeHtml(resolveImagePath(hat.image_url))}" alt="${escapeHtml(hat.name)}" loading="lazy" />
      ${outOfStock ? '<span class="out-of-stock-badge">Out of Stock</span>' : ''}
    </div>
    <div class="hat-card-info">
      <h3 class="hat-name">${escapeHtml(hat.name)}</h3>
      <p class="hat-price">${formatPrice(hat.price)}</p>
    </div>
    <div class="hat-card-actions">
      <button class="cart-button" ${outOfStock ? 'disabled' : ''}>Add to Cart</button>
      <a href="/hat/${Number(hat.id)}" class="more-details" ${outOfStock ? 'aria-disabled="true" tabindex="-1"' : ''}>View Details</a>
    </div>
  `;

  if (outOfStock) {
    card.querySelector('.more-details').addEventListener('click', (e) => e.preventDefault());
  } else {
    bindAddToCart(card.querySelector('.cart-button'), hat);
  }
  return card;
}

// ── Toast ───────────────────────────────────────────────────────────
let toastTimeout;
function showToast(message) {
  const toast = document.getElementById('toast');
  if (!toast) return;
  toast.textContent = message;
  toast.classList.add('show');
  clearTimeout(toastTimeout);
  toastTimeout = setTimeout(() => toast.classList.remove('show'), 2200);
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => updateCartBadge());
} else {
  updateCartBadge();
}

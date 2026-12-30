# Farm Management System — V1 Unified Architecture

Co-Authored-By: Claude Sonnet 5.5

This is the single reference document for the system: business rules, data models, service-layer contracts, and app boundaries, all in one place. It supersedes the three documents it was assembled from (business rules doc, API documentation doc, architecture draft) — those should be treated as historical drafts once this is in place.

No code in this document — contracts, fields, formulas, and call sequences only, described precisely enough to implement from.

---

## 1. Overview & App Boundaries

```
web      — Templates for every app, the base layout and static files, plus views and URLs
           for central pages that belong to no single app (home, dashboard). No business logic.
users    — Identity, authentication, permissions.
crm      — Customer relationships (leads, contact data, aggregated financial view).
farm     — Product catalog, batches, biological events (mortality, quarantine),
           and the core bird-movement ledger.
sales    — Orders (sales), line items, channels, customer returns, sale adjustments, customer opening balances, revenue generation.
finance  — Financial accounts, payments, expenses, transfers, cash flow.
audit    — System-wide append-only compliance logging.
```

Native Django throughout the services, models and the V1 demo screens — **no DRF in V1**. The API that comes after the demo uses DRF as an adapter only (§1.3); nothing in services, selectors or models ever imports it. Every app that mutates data exposes a `services.py` (or `services/` package) module. Every app that has screens also has its own `views.py` and `urls.py` (§1.2). Views are thin routers: parse the request, call one service function for each user action (§1.1), map the result or exception into a template context. No app writes to another app's models directly except through that app's own service functions.

```
[HTTP Request] → <app>.views → [Form/input validation] → Service function (owning app)
                                                              ↓
                                                     Models / Query layer (owning app)
                                                              ↓
                                                          Database
```

The system models real business **events** (a sale, a mortality, a payment), not spreadsheet columns or UI fields. Any originating spreadsheet or draft is a source of requirements, never a schema.

### 1.1 View Pattern (canonical shape, no code)

A view: validates HTTP-level input (types, required fields), calls the one service function that matches the user action, with plain primitives (IDs, strings, decimals, dates — never ORM objects passed across the boundary carelessly), and either redirects/renders success or catches the service's typed errors (§1.3.1) and re-renders with that message. The view does **not** re-implement any check the service already performs (e.g. a view must not pre-check "is there enough stock" before calling `confirm_sale` — that check belongs to the service, and duplicating it invites drift between the two). This is deliberate: the service is the single place a rule is enforced, so the view can never be an alternate path that skips it.

The same goes for permissions: the view never decides who is allowed to do an action. The service does, as its very first step (§2.3, §3.4). A view may hide a button the user is not allowed to use, but that is only a convenience; the real protection is in the service. Views handle two kinds of failure differently: a `ValidationFailed` or `Conflict` error becomes a message on the form, `NotFound` becomes a 404 page, and a `PermissionDenied` becomes a 403 page (§1.3.1).

**One service per user action, and why.** Each service runs in its own database transaction. If a view called two services for one click, the first could be saved and the second refused, leaving a half-finished action that the user thinks did not happen (for example a sale confirmed and its stock gone, but the payment refused). So when several steps must succeed or fail together, they are put inside one service, in the same way `confirm_sale` calls `post_bird_movement` inside its own transaction. The view then calls only that one service.

This is a rule about writing, not a limit on how a page is built:
- **Separate buttons** may call separate services. Each click is its own user action, and a partial outcome is what the user chose.
- **Reading** may use as many selectors as a page needs. Reading changes nothing.
- **Independent steps** may be called one after the other from a view only when a partial result is acceptable, and the view then tells the user clearly which step failed. This is decided on purpose for each screen, never by accident.

### 1.2 Where Views, URLs and Templates Live

- **Views and URLs belong to the app.** Each app that has screens has its own `views.py` and `urls.py`, and its views call that app's own services. The project's `config/urls.py` includes each app's URLs under a namespace (for example `users:` for `users`, `sales:` for `sales`). A screen lives in the app that owns the service it calls, even when it is reached from another app's page (a payment screen is in `finance`, even if it opens from a sale).
- **Pages that show data from several apps** (a customer page with its balance) read through that data's owning app, using its selectors, never its tables (§4.2). They write only through the owning app's services.
- **One public door per app.** An app imports another app's code only from that app's `services.py`, its `selectors.py` (for reading) or its `shapes.py` (the named inputs and results of its services, §1.3.3). It never imports another app's `models.py` or any other module of it, so an app can reorganise its insides without touching the apps that use it. `common` is shared by everyone and is the exception. A foreign key to another app's model is a text reference (for example `"crm.Customer"`), not an import, so it is allowed, in models and in migrations. Tests may read any app's models to check results. `audit` is the one that offers more than services: §8.2 lists what it offers. **Reading code stays below writing code:** a `selectors.py` imports another app's selectors or shapes, never its services. So reading can never loop back into writing, and two apps cannot import each other in a circle through their selectors (`common/test_boundaries.py` checks both rules).
- **`web` holds all templates**, in `web/templates/<app>/...` (for example `web/templates/users/login.html`, used by `users` views as `"users/login.html"`). `web` is in `INSTALLED_APPS` and template loading from apps is on, so Django finds them with no extra settings. The folder name is the namespace: one folder per app avoids two apps owning a file with the same name, where the first app in `INSTALLED_APPS` would silently win.
- **`web` also holds the base layout** (`base.html`), the shared static files, and the views and URLs of central pages that belong to no single app (home, dashboard). It does not route for other apps.
- **Tests live in a `tests/` folder inside each app** (`<app>/tests/test_*.py`, with shared test helpers in `<app>/tests/testing.py`). Tests that cross every app (the acceptance scenario of §10, the permission matrix, the random-sequence test, the integrity check) live in `ops/tests/`. Test files may import any module and read any model; the checks in `common/tests/` skip everything under a `tests` folder.
- **`common` sits below every app.** It holds what all apps share (typed errors, ledger base classes, date and money helpers, form fields). It imports **no app**, so no app can ever be pulled in a circle through it. A test in `common/tests/` enforces this.
- **`ops` holds what must know several apps.** It is the one place for code that reads or drives many apps at once and belongs to none of them: the `check_integrity` command (§2.4.8), the cross-app tests above, and later the cross-app reports (§10). **A command lives in the app whose data it works on**: `setup_roles` and the command that makes the first Admin (step 27) stay in `users`, because they use only `users` code. A command goes to `ops` only when it has to read or drive several apps. `ops` is in `INSTALLED_APPS` (Django only finds commands in installed apps). It follows the one-door rule like any other app: it imports other apps only through their `services.py`, `selectors.py` and `shapes.py`. It has no screens, so it stays when the demo screens in `web` are retired (§1.3).
- None of this changes the rules of §1.1: a view calls one service per user action and never makes a business decision.


#### 1.2.1 Shared screen pieces (step 26)
- **Everything needs a sign-in by default.** Django's `LoginRequiredMiddleware` is on, so a new page is closed until someone marks it open on purpose with `login_not_required`. Only the sign-in, password-reset and invite pages are open (`users/urls.py`). A test lists the open pages and fails if the list changes without the test changing too.
- **`common/forms.py`** holds the form pieces every screen shares: `MoneyField` (two decimal places, above zero), `DateField` (optional; blank means today), `ReasonField`, `RequestKeyForm` (a hidden `request_key` made fresh each time the form is opened and kept when the form comes back with an error, so a retry cannot post twice, §2.4.6) and `add_service_error` (puts a refusal under its field).
- **`common/pagination.py`** holds the `Page` shape and `make_page` for every list screen: 50 rows by default, 200 at most, the total count, and a page number that does not exist is corrected to the nearest one, so a stale link never shows an error (§1.3.2). **`web/templatetags/screen_tags.py`** holds the `naira` filter, so every screen writes money the same way (`₦1,234.50`).
- **A screen file touches no model.** `views.py` and `forms.py` of every app import services, selectors and shapes only, never a `models` module, not even their own app's (a test in `common/tests/test_boundaries.py` checks it). **A fixed list (a status, a type, a category) is defined once, in the owning app's `shapes.py`, as a `TextChoices` class.** The model imports that class for its own choices (and keeps the old name as an alias, for example `Batch.Status`), and the screens import it from `shapes.py`, so a list is never written twice and no screen reads a model. Form limits (name, phone, email lengths) come from `common/validators.py`, never as typed numbers. A test (`ChoicesLiveInShapesTests`) fails when a converted app defines a choices class in `models.py`; `crm` and `farm` are converted, and `sales` (26d), `finance` (26e), `users` and `audit` (26f) are converted when their screens are built. This keeps the screen layer swappable: a DRF layer uses the same doors.
- **`common/views.py`** holds `ScreenMixin` (the look-permission check, §1.3.4; a refusal is the 403 page; a `NotFound` raised anywhere in the screen is the 404 page), `ServiceFormView` (a form that calls one service: success shows a message and redirects; `ValidationFailed` shows under its field, `Conflict` as a red banner, `NotFound` as the 404 page) and `ServiceActionView` (a button that calls one service by POST only, with an optional reason: confirm, cancel, void). A screen only says which service to call and where to go next, so errors look the same everywhere (§1.3.1).
- **The menu** (`web/navigation.py`) shows an item only when the user holds its `view_*` permission. Hiding is a convenience; the page and the service still check (§1.1).
- **The built stylesheet is committed.** Tailwind is built with `npm run tw:minify` into `web/static/css/tailwind-styles.css`, and the Dockerfile does not build it, so every change to a template's classes must be followed by a rebuild and the new file committed. A test fails if the file is empty.

#### 1.2.2 Screen map
A page is shown only to a user who holds its look-permission (§3.4.6). The customer screens (26b) and the product and batch screens (26c1) and the event forms (26c2: record deaths, void deaths, start and release quarantine) and the batch forms (26c3b: place birds, void a placement, edit a batch; a batch that has not started shows a note saying when it starts) are built (step 26c was split in two to keep each step small); the customer page shows the money figures only, and its list of sales is added with the sales screens (26d). A customer form carries no `request_key`, because customers are protected from duplicates by their unique phone and email (§2.4.6); only the create forms of the services listed in §2.4.6 carry one. Every button that changes data calls the one service named, which checks its own permission again. A page may also show a part that needs another app's `view_*` permission (the part is left out when the user lacks it). The pages are added step by step (26b to 26f); a row is built when its step is built.

| Page | Address | Look-permission | Service it calls |
|---|---|---|---|
| **crm** (26b) | | | |
| Customer list and search | `/customers/` | `crm.view_customer` | none (selectors: customer list, `customer_figures_many`) |
| Customer page (balance, sales, opening balance) | `/customers/<id>/` | `crm.view_customer` | none (`customer_figures`; sales part needs `sales.view_sale`) |
| New customer | `/customers/new/` | `crm.add_customer` | `create_customer` |
| Edit customer | `/customers/<id>/edit/` | `crm.change_customer` | `update_customer` |
| **farm** (26c, built) | | | |
| Product list | `/farm/products/` | `farm.view_product` | none |
| New or edit product, switch active | `/farm/products/new/`, `/farm/products/<id>/edit/` | `farm.add_product`, `farm.change_product` | `create_product`, `update_product` |
| Batch list | `/farm/batches/` | `farm.view_batch` | none (`batch_figures`) |
| Batch page (figures, movements, quarantine, mortality) | `/farm/batches/<id>/` | `farm.view_batch` (parts need `view_birdmovement`, `view_quarantineevent`, `view_mortalityrecord`) | none |
| New batch | `/farm/batches/new/` | `farm.add_batch` | `create_batch` |
| Edit batch (product, code, start date, expected birds, notes) | `/farm/batches/<id>/edit/` | `farm.change_batch` | `update_batch` |
| Place birds | `/farm/batches/<id>/place/` | `farm.place_birds` | `place_birds` |
| Void a placement (reason beside a Void button on the batch page) | `/farm/placements/<movement id>/void/` | `farm.void_placement` | `void_placement` |
| Change batch status | `/farm/batches/<id>/status/` | `farm.change_batch` | `change_batch_status` |
| Stock correction | `/farm/batches/<id>/adjust/` | `farm.adjust_stock` | `adjust_stock` |
| Record mortality (normal or from quarantine) | `/farm/batches/<id>/mortality/` | `farm.record_mortality` | `record_mortality` |
| Void mortality | `/farm/mortality/<id>/void/` | `farm.void_mortality` | `void_mortality` |
| Start quarantine | `/farm/batches/<id>/quarantine/` | `farm.quarantine_stock` | `quarantine_stock` |
| Release quarantine | `/farm/quarantine/<id>/release/` | `farm.release_quarantine` | `release_quarantine` |
| **sales** (26d) | | | |
| Sale list | `/sales/` | `sales.view_sale` | none (`sale_figures`) |
| Sale page (items, returns, adjustments, payments, figures) | `/sales/<id>/` | `sales.view_sale` (parts need `view_saleitem`, `view_salereturn`, `view_saleadjustment`, `finance.view_payment`) | none |
| New draft sale, edit draft | `/sales/new/`, `/sales/<id>/edit/` | `sales.add_sale`, `sales.change_sale` | `create_draft_sale`, `update_draft_sale` |
| Add, edit, remove an item | `/sales/<id>/items/...` | `sales.change_sale` | `add_sale_item`, `update_sale_item`, `remove_sale_item` |
| Confirm, cancel | `/sales/<id>/confirm/`, `/sales/<id>/cancel/` | `sales.confirm_sale`, `sales.cancel_sale` | `confirm_sale`, `cancel_sale` |
| Record or void a return | `/sales/<id>/return/`, `/sales/returns/<id>/void/` | `sales.record_return`, `sales.void_return` | `record_return`, `void_return` |
| Record or void an adjustment | `/sales/<id>/adjust/`, `/sales/adjustments/<id>/void/` | `sales.record_adjustment`, `sales.void_adjustment` | `record_sale_adjustment`, `void_sale_adjustment` |
| Record or void an opening balance | `/sales/opening-balances/new/`, `/sales/opening-balances/<id>/void/` | `sales.record_opening_balance`, `sales.void_opening_balance` | `record_opening_balance`, `void_opening_balance` |
| **finance** (26e) | | | |
| Account list (balance) and account page (ledger) | `/finance/accounts/`, `/finance/accounts/<id>/` | `finance.view_financialaccount` (ledger needs `finance.view_financialtransaction`) | none (`account_current_balance_many`) |
| New, edit, deactivate account | `/finance/accounts/new/`, `.../<id>/edit/`, `.../<id>/deactivate/` | `finance.add_financialaccount`, `finance.change_financialaccount` | `create_financial_account`, `update_financial_account`, `deactivate_financial_account` |
| Take a payment (sale, or opening balance) | `/finance/sales/<id>/pay/`, `/finance/opening-balances/<id>/pay/` | `finance.add_payment` | `record_customer_payment`, `record_opening_balance_payment` |
| Refund | `/finance/sales/<id>/refund/` | `finance.record_refund` | `record_refund` |
| Void a payment or refund | `/finance/payments/<id>/void/` | `finance.void_payment` | `void_payment` |
| Expense list, new, void | `/finance/expenses/`, `.../new/`, `.../<id>/void/` | `finance.view_expense`, `finance.add_expense`, `finance.void_expense` | `record_expense`, `void_expense` |
| Transfer list, new, void | `/finance/transfers/`, `.../new/`, `.../<id>/void/` | `finance.view_transfer`, `finance.execute_transfer`, `finance.void_transfer` | `execute_transfer`, `void_transfer` |
| Lock date | `/finance/lock/` | `finance.view_periodlock`, `finance.set_lock_date` | `set_lock_date` |
| **users and audit** (26f) | | | |
| User list and page | `/users/`, `/users/<id>/` | `users.view_user` | none |
| Invite, edit, resend invite, give or remove a role, deactivate | `/users/new/`, `/users/<id>/...` | `users.manage_users` | `create_user`, `update_user`, `resend_invite`, `assign_user_permissions`, `deactivate_user` |
| Audit log (filters) | `/audit/` | `audit.view_auditlog` (Admin and Viewer) | none |
| **web** (26a) | | | |
| Home (cards for what the user may open) | `/` | any signed-in user | none |

**Negative balances on screen (decided with Dave, 2026-12-26).** A void is never blocked by a balance (§2.4.7), so a void can take an account below zero. The screens make sure no one does it without noticing:
- **Warning before a void.** On the void pages that can take money out of an account (voiding a payment, voiding a transfer: it takes money from the destination account), the page first shows what the balance of each affected account will be after the void. When any would be below zero, it shows a red warning, and the void goes ahead only when the user presses the confirm button on that page. This is a convenience, not a rule: the service still never refuses. It needs one small read-only function in `finance.selectors` that says what a void takes from each account (named when it is built, step 26e).
- **A red note** on the account list and the account page whenever the balance is below zero, with the words "balance is below zero".
- `check_integrity` keeps reporting it as a warning (§2.4.8).

### 1.3 API Layer (planned for after the V1 demo)

The V1 screens are a demo. The real frontend will be a separate Next.js app, and mobile apps will follow, all talking to this backend through an API. The API is one more adapter in front of the same services (§1.1). It adds no business rules and gives no one a way around a service. Four of the parts below are needed from the first line of service code, because the demo uses them too (§1.3.1 to §1.3.4). Three are built with the API itself (§1.3.5 to §1.3.7).

#### 1.3.1 Typed errors *(needed from day one)*
Services refuse a request only by raising one of these errors. They never return a message string or `False`. Each adapter turns an error into its own response in one place, so the demo screens and the API behave the same.

| Error | Meaning | API status | Carries |
|---|---|---|---|
| `ValidationFailed` | the input itself is wrong (blank reason, negative amount, too many decimals, a date out of range) | 422 | `code`, `message`, and `field` when it is about one field |
| `Conflict` | the input is fine, but the data does not allow it right now (not enough stock, balance too low, already voided, more than is owed) | 409 | `code`, `message` |
| `NotFound` | the record does not exist | 404 | `entity`, `id` |
| `PermissionDenied` | the user lacks the permission (§2.3). This is Django's own class | 403 | `message` |

Not being signed in (401) is dealt with by authentication before any service runs.

Every refusal has a short, stable `code` in lowercase words (for example `insufficient_stock`, `overdraft`, `already_voided`). It is written next to the rule when that service is built. A published code never changes, though its message may be reworded. The classes live in one small shared module.

#### 1.3.2 Reading data: selectors *(needed from day one)*
- Each app has a `selectors.py` for reading. Selectors are read-only: no transaction, no audit entry, no permission check (view permissions are checked in the view layer, §3.4.6).
- Every list has filters (a fixed list of allowed ones), a stable order, and **pagination**: 50 per page by default, 200 at most, with the total count.
- **Derived figures are worked out in bulk.** A list of sales shows total, paid and outstanding for the whole page in a small, fixed number of database queries, never one query per row. The single-record formulas in §5.2, §6.2 and §7.2 stay the definition. A test checks that the bulk version gives exactly the same answers. **Naming:** a bulk twin takes a list of ids and returns a dictionary of id to answer, named `<single name>_many` (for example `account_current_balance_many`); a bundle of several figures of one kind of record is named for it (`batch_figures`) and returns a frozen dataclass per id. An id that is not a record of the app is left out of the answer; an app that cannot tell whether a record exists (finance, for a sale id) answers every id and gives zero when nothing is found. A repeated id counts once, and an empty list asks nothing and costs no query. A test counts the queries and requires the same number for 1 record and for 20.
- A selector returns data from its own app only. Other apps and pages call the selector, never the tables (§1.2).
- The minimum set is one list and one detail per main record: customers, products, batches (with live, quarantined and available), sales (with items, returns, adjustments and payments), customer opening balances (with their payments), financial accounts (with balance), transactions, expenses, transfers, mortality, quarantine events, and the audit log. Exact names are decided when each is built.

#### 1.3.3 Inputs and outputs of services *(needed from day one)*
- **What a service returns.** The record it created or changed: `confirm_sale` returns the `Sale`, `record_return` the `SaleReturn`, a void returns the voided record, `execute_transfer` the `Transfer`. If the same `request_key` is sent again, it returns the record that already exists (§2.4.6). The adapter then reads the new figures through selectors and sends them back, so a client always sees the state after the action.
- **How values look outside.** Money is text with exactly 2 decimal places (`"4500.00"`), dates are `YYYY-MM-DD`, date-times are ISO 8601 with the time-zone offset, ids are numbers, statuses are the upper-case words used in the models. One shared place defines this for every adapter.
- **Type hints.** Every service and selector signature has type hints (ids are whole numbers, money is `Decimal`, dates are `date`, optional values are marked optional). A type checker runs as part of the build, and its strictness is raised gradually.
- **Structured input.** Where a service takes a list of structured lines, such as the items of `record_return` (sale item and quantity), each line is a small frozen `dataclass` (for example `ReturnLine`) and not a loose pair. A dataclass holds plain values only, so the rule of §1.1 (plain values across the boundary) still holds.
- **No unnamed dictionaries.** Every dictionary that a service or selector takes or returns has a named shape, so the keys and their types can be read in one place. This includes selector filters and any figures a selector returns beside a record. The shapes live in a `shapes.py` in the app that owns them. A `TypedDict` is used for updates and filters, where a key may be left out. A frozen `dataclass` is used for new data, lines and results.
- **Inputs named now** (a selector's shapes are named when it is built):

| Shape | Kind | Used by | Fields |
|---|---|---|---|
| `CustomerData` | dataclass | `create_customer` (`data`) | `name: str`; `phone`, `email`: `str` or `None` (default `None`); `address`, `notes`: `str` (default empty) |
| `UserData` | dataclass | `create_user` (`data`) | `username`, `email`, `first_name`, `last_name`: `str` (names default empty). There is no password: the person chooses it from the invite link |
| `UserChanges` | TypedDict | `update_user` | `username`, `email`, `first_name`, `last_name`: `str` |
| `CustomerChanges` | TypedDict | `update_customer` | `name: str`; `phone`, `email`: `str` or `None`; `address`, `notes`: `str` |
| `ProductChanges` | TypedDict | `update_product` | `name: str`; `sku`: `str` or `None`; `is_active: bool` |
| `DraftSaleChanges` | TypedDict | `update_draft_sale` | `customer_id: int`, `channel: str`, `discount: Decimal` |
| `SaleItemChanges` | TypedDict | `update_sale_item` | `quantity: int`, `unit_price: Decimal` |
| `AccountChanges` | TypedDict | `update_financial_account` | `name: str`, `is_active: bool`, `opening_balance: Decimal`, `opening_date: date` |
| `ReturnLine` | dataclass | `record_return` (`items`) | `sale_item_id: int`, `quantity: int` |
| `FieldChange` | TypedDict | audit entry of an update (§8.1), one per changed field | `from`, `to`: values that can be saved as JSON |

- **In every `...Changes` shape each key is optional.** A key that is left out means "do not change it". A key sent as `None` means "clear it", and is allowed only where the table says `None`.
- **A shape is a label, not a check.** Python does not enforce it while the app runs. So each update service refuses, with `ValidationFailed` naming the field, any key that is not in its shape (for example `type` on an account, or `status` on a draft sale), and then checks the values (§2.4).
- **No pydantic.** DRF serializers check the shape of API input, Django forms do it for the demo screens, and the services check the business rules. A fourth checking layer would only repeat them. This can be revisited only if DRF is ever dropped.

#### 1.3.4 Permission to look at data *(needed from day one)*
- One shared helper answers "may this user look at this?" from the built-in `view_*` permissions (§3.4.6). For the demo screens it is `ScreenMixin` in `common/views.py` (§1.2.1), which uses Django's permission check, and the API uses it through a DRF permission class. (Step 26 put it in `common`, not `users`, because every app's views need it and `common` is the one place all apps may import.) There is one definition of who may look at what, so the two cannot drift apart.
- `GET /api/v1/me/` returns the user's id, name, roles and the list of permission names they hold (custom ones included), so the frontend can show or hide buttons. This is a convenience only: the services still make every decision (§2.3).

#### 1.3.5 Where the API code lives *(built with the API)*
- Each app gets `api_views.py`, `serializers.py` and `api_urls.py` next to its demo `views.py` and `urls.py`. The project's `config/urls.py` mounts them under `/api/v1/<app>/`.
- The pieces every app shares (the handler that turns typed errors into responses, the pagination class, the authentication class) sit in one small shared module in the project configuration.
- When the demo is retired, the demo `views.py`, `urls.py` and the `web` templates are deleted. No service, selector or model changes.

#### 1.3.6 DRF rules *(built with the API)*
- DRF is used only in the API files of §1.3.5. Services, selectors and models never import it.
- **Serializers check shape, not business rules.** They check types, required fields and formats, and they format the output. A business rule lives only in a service (§1.1).
- **Writes use explicit views** (`APIView` or `GenericAPIView`) that call one service per user action (§1.1). Do **not** use `ModelViewSet`, or a serializer's `create()` and `save()`, on business models: they write straight to the tables and skip permissions, locks and audit. Read-only list and detail views are fine, backed by selectors.
- One exception handler turns typed errors into responses of the form `{code, message, field}` (§1.3.1).
- **Money is accepted as text only.** An amount sent as a JSON number (for example `4500.1` instead of `"4500.10"`) is refused with `ValidationFailed`, because it has already been through floating-point on the way in. The text must have at most 2 decimal places (§2.4.1).
- `request_key` is accepted as an `Idempotency-Key` header. A repeated call returns the same result as the first (§2.4.6).
- Login and write endpoints are rate-limited. The API publishes a generated schema (OpenAPI) for the frontend.

#### 1.3.7 Token authentication *(built with the API)*
- **Stored tokens, not signed ones.** A client signs in with its credentials and gets one random token for that device or session. The database keeps only a hash of each token, with its expiry and the time it was last used, and a token can be revoked at once. There is no separate refresh token, because a token that can be revoked instantly does not need a short life. Web tokens expire sooner than mobile ones. Signed tokens (JWT) are not used: their main benefit, checking a login without asking the database, is already given up here, because every request reads the user and permissions from the database (below). A maintained library may provide the tokens, or a small module in `users` can; that is decided when this is built.
- **Browsers.** The Next.js server keeps the tokens in httpOnly, Secure, SameSite cookies and calls this backend with an `Authorization: Bearer` header. Scripts in the browser never see a token. Mobile apps keep tokens in the platform's secure storage. Django authenticates by header, not by cookie, so the API needs no CSRF protection. Protecting the cookies from CSRF is the Next.js server's job.
- **Permissions are not stored in the token.** They are read from the database on each request, so a role change takes effect at once.
- **Deactivating a user.** The API rejects a token whose user is inactive, and `authorize()` refuses inactive users too (§3.4.1), so even a stolen, unexpired token cannot change any data after `deactivate_user`. `deactivate_user` also revokes all of the user's tokens, and so does a password change or reset.
- Sign-in (`LOGIN`), and sign-out or a client revoking its own token (`LOGOUT`), are recorded with `audit_user_session` (§3.2). Tokens revoked by `deactivate_user` are covered by that action's own audit entry. Sign-in attempts are rate-limited. Tokens never appear in URLs or logs.


---

## 2. Cross-Cutting Principles (apply to every app)

### 2.1 Core Principles

These eight principles apply to every app. Other parts of this document refer to them as "principle 1" to "principle 8".

1. **One source of truth.** The database, through Django models and service functions, is the sole authority for prices, totals, balances, quantities, and payment status. The UI never computes or is trusted for any of these.
2. **Events, not counters.** State changes are new records (a movement, a payment, a transaction), never in-place mutation of a running total.
3. **Derive, don't store.** Customer balances, sale totals/status, batch stock levels, and account balances are computed at read time from underlying records, not persisted redundantly (unless a later, specific performance need justifies a cache — which would then be documented as denormalization of a derived value, not a new source of truth). **Each derived figure is defined in exactly one named place** — a line's value (§6.1), a sale's total and `outstanding_balance` (§6.2), `available_quantity` (§5.2), an account balance (§7.2) — and every screen, selector and report uses that one definition, never its own copy. A test with fixed example figures guards each definition, so a later change to a formula cannot silently change old results.
4. **No destructive deletes on posted records.** `Sale`, `SaleReturn`, `SaleAdjustment`, `CustomerOpeningBalance`, `Payment`, `FinancialTransaction`, `BirdMovement`, `MortalityRecord`, `QuarantineEvent`, `Expense`, `Transfer` are never hard-deleted once posted. A mistake is fixed with a new compensating entry, by voiding a payment, refund, return, adjustment, opening balance, expense, transfer or mortality record (principle 8), or, for a sale, by cancelling it. The only rows ever deleted are the lines of a `DRAFT` sale (`remove_sale_item`), which have not touched stock or money.
5. **Atomicity.** Every multi-step business operation runs inside one `transaction.atomic()` block, start to finish, including any cross-app service calls it makes and its audit call (see §2.2).
6. **Attribution.** Every mutating action carries the acting user (`created_by` / `received_by`). All such FKs use `on_delete=PROTECT` so history can never be orphaned by a user deletion.
7. **Concurrency safety.** Any check-then-consume operation against a derived stock figure (confirming a sale, starting a quarantine) acquires a row-level lock on the batch first, inside the same transaction as the check and the write, so two simultaneous operations can't both succeed against stock that only covers one of them. This is a named, reusable service (`farm.services.acquire_batch_lock`, §5.3), not an ad hoc lock taken independently by each caller. **Lock order:** a service that takes a typed money date takes the period lock (§7.3) before anything else. Then, when one operation needs several row locks, it always takes the `Sale` row first, then the batch rows in ascending batch id. Money services take the account rows in ascending account id, after any `Sale` or opening balance row they lock, and never together with batch rows (no service needs both batches and accounts). This covers the services that check an account balance (`record_refund`, `record_expense`, `execute_transfer`), the two payment services (`record_customer_payment`, `record_opening_balance_payment`) and the account services (`update_financial_account`, `deactivate_financial_account`). One fixed order stops two requests from each holding a lock the other one needs (a deadlock). Services that decide based on a sale's payments, refunds or returns (`add_sale_item`, `update_sale_item`, `update_draft_sale`, `remove_sale_item`, `confirm_sale`, `cancel_sale`, `record_customer_payment`, `record_refund`, `record_return`, `record_sale_adjustment`, `void_payment`, `void_return`, `void_sale_adjustment`) lock the `Sale` row first, so no concurrent request can change those figures between the check and the write. The services that work on a customer's opening balance (`record_opening_balance_payment`, `void_opening_balance`, and `void_payment` when the payment belongs to one) lock the `CustomerOpeningBalance` row first instead; none of them also needs a sale or a batch.
8. **Correction, not silent edit.** An incorrect historical entry is fixed with a compensating entry (e.g. `+5` reversing a mistaken `-5`), never by editing the original row. **Voiding follows the same rule:** the original row stays, is marked `VOIDED` with who, when and why, and the reversing entries are new rows. The void marker is the only thing ever changed on a posted row. The reversing entries carry the date the void is done, never the date of the original, so a locked period is never changed (§2.4.2).

### 2.2 The Atomic-Audit Rule

**Every service function that mutates data also calls `audit.services.log_event()`, and that call is inside the same `transaction.atomic()` block as the mutation — never after it, never in a separate transaction, never conditionally skipped.**

`log_event()` does not open its own transaction; it participates in whichever atomic block its caller is already inside. Because Django's `transaction.atomic()` blocks nest and roll back together, this means: if the business write fails, no audit row is created; if the audit write fails, the business write rolls back too. There is no code path where a mutation persists without its audit entry, or vice versa. This is a structural property of every mutating service in this document, not a per-function reminder — §8 (`audit`) provides the one function that makes it true, and the rule governs every mutating service listed in §§3–7.

### 2.3 The Authorization Rule

**Every user-facing service that mutates data checks permission first, before it opens a transaction, takes a lock, or writes anything.**

- The check is one line: `users.services.authorize(user, "<app>.<permission>")` (§3.4.1).
- The order inside every mutating service is always: **authorize → open `transaction.atomic()` → validate and lock → write → audit → commit.** A denied request fails immediately and touches nothing.
- Services check **permissions**, never **roles**. Roles (Farm Manager, Sales Staff, and so on) are only bundles of permissions, defined in one place (§3.4.4), so changing what a role can do never requires changing service code.
- Only the outermost service checks. Internal functions that other services call (`post_bird_movement`, `acquire_batch_lock`, `acquire_period_lock`, `acquire_account_lock`, `acquire_sale_lock`, `acquire_opening_balance_lock`, `start_quarantine`, `void_quarantine`, `audit.log_event`, `audit_user_session`) do not check permission themselves. They are internal and are never called from views.
- Every mutating service takes the acting user as a required argument named `user`.

### 2.4 Validation & Guardrails

This is the one list of limits that keeps odd data out. Each service enforces them first (so the user gets a clear message), and the database enforces the structural ones again as a second line of defence (§2.4.5). Anything not listed here is not allowed to be looser than what the individual service says.

**Where each check happens.** Each layer asks its own question. The example is "record 5 dead birds".

| Layer | Its job | In the example | When it says no |
|---|---|---|---|
| Form (demo) or serializer (API) | Shape only: types, required fields, formats | Is "5" a whole number? Is the date a date? | A message on the field |
| Service | The main guard: permission, the limits below, business rules | May this user record deaths? Is 5 within the limits? Are 5 birds available? | A typed error (§1.3.1), or `PermissionDenied` |
| Model | Declares fields, choices and database rules | `quantity` is a positive whole number | It is not a check on its own: Django's `save()` does not run model validation |
| Database | Last safety net for structural rules (§2.4.5) | The stock movement cannot be zero, and a mortality movement must be negative | The write fails and the whole transaction rolls back |

A service checks even when a form or serializer already did, because not every call comes through one. Forms and serializers never repeat a business rule (§1.1).

#### 2.4.1 Values and text
- **Money** is `Decimal`, never a float. Every money column is `max_digits=14, decimal_places=2`. An amount typed with more than 2 decimal places is refused, never rounded. Payments, refunds, expenses, transfers, adjustments and opening balances must be `> 0`. Discount, `unit_price` and a financial account's `opening_balance` (its starting balance, not a customer's opening balance) must be `>= 0`.
- **Quantities** are whole numbers. Every single entry (a movement, a sale line, a return line, a quarantine, a mortality) is between `1` and `1,000,000` (`MAX_QTY`). `adjust_stock` uses the same limit on its absolute value.
- **Text** is trimmed before it is checked. Required text cannot be blank. Every `reason`, `void_reason` and `cancel_reason` must be at least 3 characters.
- **Length limits:** names 120; `sku`, batch `code`, `sale_number` 40; phone 20; email 254; reasons and `cause` 500; notes and address 2,000.
- **Codes are compared ignoring upper/lower case.** `sku` and batch `code` are saved in capitals. Financial account names and emails are compared ignoring case.
- **Unknown IDs** (a batch, sale, customer or account that does not exist) are a `NotFound` error (§1.3.1) shown to the user, never a server error.

#### 2.4.2 Dates
- **Business time zone** is `Africa/Lagos`. "Today" always means today in that zone. Dates are plain dates; times are stored with a time zone.
- **Every row keeps two dates.** `date` is when the thing happened. `created_at` is when it was entered; the system sets it and nobody can change it. The app is not connected to a bank, so money is often entered hours or days late.
- **Money and sale dates may be typed by the user** (default today). This covers `confirm_sale`, `record_customer_payment`, `record_opening_balance_payment`, `record_refund`, `record_expense` and `execute_transfer`. The rules:

| Rule | Applies to |
|---|---|
| Not after today | all six |
| Not more than `MONEY_BACKDATE_DAYS` ago (setting, default 30) | all six |
| Not on or before the lock date | all six |
| Not before the account's `opening_date`, or the money would be counted twice | the five money services (both accounts for a transfer) |
| Not before the sale `date` | customer payment, refund |
| Not before the opening balance's `date` | opening balance payment |
| Not before the `start_date` of any batch on the sale | `confirm_sale` |

- **The lock date** protects figures that have been checked, for example a month compared with the bank statement. It is set with `set_lock_date` (§7.3). Nothing above can be dated on or before it. With no lock date set, only the 30-day limit applies, so figures for recent days can still change.
- **Dates the system sets, always today:** sale cancellations, voids and their reversals, sale adjustments and opening balances. They are decisions made in the app.
- **A backdated entry must make sense on every day from its date to today** (§2.4.7 for account balances; §7.3 for refunds).
- **Farm events may be dated by the user**, because they move no money. They follow one rule set, controlled by one setting, `FARM_BACKDATE_DAYS` (default 7). The lock date does not apply to them, because they move no money:

| Date | Default | Rule |
|---|---|---|
| Batch `start_date` | — (required) | Not after today. A future date is allowed only for a `PLANNED` batch |
| Mortality `date` | today | Not after today; not more than `FARM_BACKDATE_DAYS` ago; not before the batch `start_date`; for a mortality from quarantine, not before the `date` of that `START` |
| Quarantine start `date` | today | Same rule as mortality |
| Quarantine release `date` | today | Same rule as mortality; not before the date of the incident it releases |
| Return `date` | today | Same rule as mortality; not before the sale `date` |
| `adjust_stock` `date` | today | Same rule as mortality |

- Reversals, voids and system-made events (for example the quarantine started by a return) use today's date, except where noted (a return's quarantine uses the return's date).

#### 2.4.3 Allowed status changes
Anything not in these tables is refused. A status never changes to itself (that would only add a meaningless audit row).

| Record | Allowed changes |
|---|---|
| `Sale` | `DRAFT → CONFIRMED`, `DRAFT → CANCELLED`, `CONFIRMED → CANCELLED` (only when §6.3 allows). `CANCELLED` is final |
| `Batch` | `PLANNED → ACTIVE`, `PLANNED → CANCELLED`, `ACTIVE → COMPLETED`, `ACTIVE → CANCELLED`. `COMPLETED` and `CANCELLED` are final. Moving to `ACTIVE` needs `start_date` not after today. Moving to `COMPLETED` needs `available_quantity == 0` and nothing in quarantine. Moving to `CANCELLED` needs that no confirmed sale uses the batch |
| `Payment`, `SaleReturn`, `SaleAdjustment`, `CustomerOpeningBalance`, `Expense`, `Transfer`, `MortalityRecord` | `POSTED → VOIDED`. `VOIDED` is final, and a record is voided only once |
| `Product`, `FinancialAccount` | `is_active` can be switched either way. An account can be deactivated only when its balance is `0`, and an account that is switched to inactive through `update_financial_account` follows the same rule (§7.3) |

**Batch status gates selling:** a sale line can only be added to, and a sale can only be confirmed from, an `ACTIVE` batch of an active product. Mortality, quarantine, returns and stock adjustments are allowed on a batch in any status, because birds that exist must always be recordable. The one exception is a batch that has not started yet (a future `start_date`): it has no birds, so these are refused (`batch_not_started`).

#### 2.4.4 Things that must always be true
These are the facts the integrity check (§2.4.8) looks for. A test and the check use this same list.

- **Stock.** For every batch: `live_quantity >= 0`, `quarantined_quantity >= 0`, `available_quantity >= 0`, and `available_quantity <= live_quantity`. Every quarantine incident has `quarantine_remaining >= 0`. Every `RELEASE`, `DIED`, `DIED_REVERSAL` and `VOID` event is on the same batch as the `START` it points to. Every `PLACEMENT_REVERSAL` points at a `PLACEMENT` of the same batch and the same number of birds, and every placement that was reversed has a `VOID` audit entry. Every `DIED` event points at a mortality record of the same batch and the same quantity. If that record is `POSTED` it has no `DIED_REVERSAL`; if it is `VOIDED` it has exactly one. Every `DIED_REVERSAL` points at a `DIED` of the same batch and quantity whose mortality is `VOIDED`.
- **Sales and stock.** A `DRAFT` sale has no movements. A `CONFIRMED` sale has exactly one `SALE` movement per item. A `CANCELLED` sale that was confirmed has one `SALE` and one `SALE_REVERSAL` per item. A `CONFIRMED` sale has `total > 0`, and `discount <= subtotal`. A `CANCELLED` sale has `net_paid == 0` and no `POSTED` return or adjustment.
- **Returns.** For every sale item, returned quantity is never more than the quantity sold.
- **Money.** For every sale: `amount_refunded <= amount_paid`, and `outstanding_balance >= 0`. A sale that is not `CONFIRMED` shows `outstanding_balance == 0`. Each `Payment` has the same amount as its transaction, and the transaction direction matches its type (`PAYMENT` is `IN`, `REFUND` is `OUT`). Every `Payment` points at exactly one of a sale or an opening balance, and a payment on an opening balance is always of type `PAYMENT`. For every opening balance: `amount_paid <= amount`, a `VOIDED` one has no `POSTED` payment, and a customer has at most one `POSTED` opening balance.
- **Reversals.** Every `VOIDED` payment, refund or expense has exactly one reversal, and every voided transfer has exactly two. Every reversal has the same account and amount as the transaction it reverses, the opposite direction, and is used by only one void.
- **Dates.** No transaction is dated before its account's `opening_date`, no payment is dated before its sale (or opening balance), and nothing is dated after today.
- **Users.** At least one active user holds the `Admin` role.
- **Audit.** Every row of an auditable model has a matching audit entry, and every voided row has a `VOID` entry.
- **Warning only:** an account balance below zero. Voids are allowed to cause it (§2.4.7), so it is reported, not treated as damage.

#### 2.4.5 Protecting the data from side doors
- **Ledgers cannot be changed.** `BirdMovement`, `QuarantineEvent`, `FinancialTransaction`, `PeriodLock` and `AuditLog` refuse every update and delete: saving an existing row, deleting a row, and the bulk `update()`, `delete()` and `bulk_update()` all raise an error.
- **Void-marker models can change only their void fields.** `MortalityRecord`, `Payment`, `Expense`, `Transfer`, `SaleReturn`, `SaleAdjustment` and `CustomerOpeningBalance` can change only `status`, `voided_by`, `voided_at` and `void_reason`, and only through their void service. They can never be deleted. `Sale` and `SaleItem` change only while `DRAFT`, through the draft services.
- **Django admin is read-only** for every business model, and for users and roles (Django's own Group screen is removed. A read-only screen for the `Role` proxy of `Group`, in `users/admin.py`, lists the roles under Users. `Role` adds no table and is used only there; services and `setup_roles` keep using `Group`). Nothing is added, edited or deleted there, so a role's permissions cannot drift from the table in §3.4.5. Users and roles are managed through the `users` services and the `setup_roles` command.
- **Internal functions refuse to run outside a transaction.** `post_bird_movement`, `acquire_batch_lock`, `acquire_period_lock`, `acquire_account_lock`, `acquire_sale_lock`, `acquire_opening_balance_lock`, `start_quarantine`, `void_quarantine` and `audit.log_event` all raise an error if there is no open `transaction.atomic()` block. This stops anyone calling them from a view or the shell by mistake.
- **Database rules (second line of defence)**, in addition to the field rules above:
  - `BirdMovement`: `quantity` is not zero; the sign matches the type (`PLACEMENT`, `RETURN`, `SALE_REVERSAL`, `MORTALITY_REVERSAL` positive; `SALE`, `RETURN_REVERSAL`, `MORTALITY`, `PLACEMENT_REVERSAL` negative; `ADJUSTMENT` either); `reference_id` is empty exactly for `PLACEMENT` and `ADJUSTMENT`; one movement per (`type`, `reference_id`) for every type except those two, so nothing can be posted twice (a placement can be reversed once). A batch may have any number of placements.
  - `QuarantineEvent`: `quantity > 0`; `origin` is empty exactly for `START`; `reference_id` is set for `DIED`, `DIED_REVERSAL` and `VOID` and empty for `RELEASE`; at most one `VOID` per `START`; at most one `DIED` and at most one `DIED_REVERSAL` per mortality record.
  - `FinancialTransaction`: `amount > 0`; `reverses` is set exactly for `REVERSAL`, and is unique; a `CUSTOMER_PAYMENT` is `IN`, and a `CUSTOMER_REFUND` or `EXPENSE` is `OUT`. `Payment`: `amount > 0`.
  - Every void-marker model: `status` is `VOIDED` exactly when `voided_by`, `voided_at` and `void_reason` are all set.
  - `Payment`: exactly one of `sale` and `opening_balance` is set, and `opening_balance` is allowed only with type `PAYMENT`. `CustomerOpeningBalance`: `amount > 0`, and at most one `POSTED` row per customer.
  - `Sale`: `discount >= 0`; a `CONFIRMED` sale has `date` and `confirmed_at`. `SaleItem`: `quantity > 0`, `unit_price >= 0`.
  - `SaleAdjustment`: `amount > 0`; a `RETURNED_BIRDS` adjustment has a return.
  - `SaleReturnItem`: `quantity` from `1` to `MAX_QTY`; a sale item appears only once in a return. Its rows refuse every change and delete; the void marker on the `SaleReturn` covers them.
  - Unique (ignoring case): `sku` (when given), batch `code`, financial account name, customer email and phone (when given), `sale_number`.
- **One database engine.** PostgreSQL is used everywhere, including development and tests. SQLite silently ignores row locks (`select_for_update`, principle 7), stores decimals as floating-point numbers, and treats some database rules differently, so passing tests on it would prove nothing about the locking and money rules.
- **A direct write that skips a service is a defect**, found by code review and by the integrity check, never something to work around.

#### 2.4.6 Double-submit protection
A double click or a retry on a slow connection must never post the same thing twice. Every service that creates a record takes one extra optional argument, `request_key`, a random unique value made when the form is shown and sent with the form. The services are: `create_draft_sale`, `record_mortality`, `quarantine_stock`, `release_quarantine`, `adjust_stock`, `record_return`, `record_sale_adjustment`, `record_customer_payment`, `record_opening_balance`, `record_opening_balance_payment`, `record_refund`, `record_expense`, `execute_transfer`.
- The key is saved on the record it creates (a nullable, unique `request_key` column on `Sale`, `MortalityRecord`, `QuarantineEvent`, `BirdMovement` (manual adjustments only), `SaleReturn`, `SaleAdjustment`, `CustomerOpeningBalance`, `Payment`, `Expense` and `Transfer`).
- If the key is already saved, the service returns the record that already exists and writes nothing, so there is no second record and no second audit entry. If another request wins a race, the unique column makes the loser do the same.
- Voids need no key: a second void of the same record is already refused because the record is no longer `POSTED`.
- Customers, products, batches, accounts and users need no key: their unique codes and names already refuse a duplicate.

#### 2.4.7 No overdraft
A new `OUT` entry (a refund, an expense, or the source side of a transfer) is refused when it would take its account below zero. The balance is checked at the end of **every day from the entry's date to today**, not only today, so a backdated entry cannot spend money that arrived later. This daily check leaves out voided transactions and their reversals, so a mistake that was voided does not block the corrected entry. The check runs while the account row is locked (`acquire_account_lock`), so two requests cannot both spend the same money. Voids are exempt: they are corrections and are never blocked by a balance, so a balance can go below zero through a void. The integrity check reports that as a warning.

#### 2.4.8 Integrity check
`check_integrity` is a read-only management command that tests everything in §2.4.4 against the real data and prints each problem it finds. It exits with an error when it finds one. It never repairs anything on its own. It runs after every deploy and every night, as a scheduled job (the web machines stop when idle, so the schedule lives outside them), and an alert is sent when it finds a problem or fails to run. A report with no problems is part of the acceptance test (§10).

**How it is built (step 24).** The command is `ops/management/commands/check_integrity.py` (`ops` is the app for work that spans apps, §1.2). It asks each app in turn (`users`, `crm`, `farm`, `sales`, `finance`) through that app's one public door, `selectors.integrity_problems()`. The logic sits in the app's own `integrity.py`, which only `selectors.py` imports. Shared pieces (the `IntegrityProblem` shape and the helpers that build the list) are in `common/integrity.py`. Each problem has a short code such as `stock.live_negative`, the checks named in §2.4.4, and a detail line with the record ids. The command prints one line per problem, `PROBLEM [app] code: detail`, or `WARNING [app] code: detail`, then fails with `Integrity check failed: N problem(s), M warning(s).` when there is at least one problem. A warning alone (today only a negative account balance, §7.3) is printed but does not fail the command. With nothing wrong it prints `No problems found.` and exits normally. It writes nothing, not even an audit entry.

**Audit entries.** For every product, batch, movement, quarantine event, mortality record, customer, user, sale, sale item, return, adjustment, opening balance, financial account, period lock, payment, expense and transfer, the check also looks for the `CREATE` entry in the audit log, and for a `VOID` entry on every voided mortality, return, adjustment, opening balance, payment, expense and transfer. Because every user needs a `CREATE` entry, the setup command that makes the first Admin must write one (`log_event(user, CREATE, user)`); an Admin made directly in the database is reported.

---

## 3. `users` App

*Identity, authentication, permissions, and system access profiles.*

### 3.1 Data Model

**`User`** — a custom user model: a subclass of Django's `AbstractUser`, set as `AUTH_USER_MODEL` before the first migration is ever run. A proxy of the built-in user is not enough, because it does not change the table.
- V1 adds no extra fields. The model exists so fields and constraints can be added later without rebuilding the user table and every table that points at it.
- `username` is stored in lower case and is unique ignoring upper/lower case, enforced by the database (`UniqueConstraint(Lower("username"))`, like the email one). `create_user` and `createsuperuser` lower-case it, and sign-in looks names up in lower case (in the user manager, so the login page and the admin login behave the same), so `Dave` and `dave` are the same person.
- A new user starts with an unusable password (Django's `set_unusable_password()`), so they cannot log in until they set one from the invite link (§3.2).
- `email` is required and unique, ignoring upper/lower case, enforced by the database (not only by a form).
- Every other app refers to the user through `settings.AUTH_USER_MODEL` (and `get_user_model()` in code), never by importing a user class directly.
- Enforces an immutable relation constraint (`on_delete=PROTECT`) on every downstream transactional model that references it (Sales, Payments, MortalityRecords, etc.), so operational history can never be orphaned.

### 3.2 Services (`users/services.py`)

**`create_user(data, user)`**
- **Permission:** `users.manage_users`
- `data` is a `UserData` (§1.3.3). Returns the new `User`. There is no public sign-up: an Admin invites every account.
- The account starts **active, with no roles and an unusable password**. No Admin ever types or sees a password. The service sends one **invite email** with a one-time link to the welcome page, where the person chooses a password. Roles are added afterwards with `assign_user_permissions`.
- **Preconditions:** the username is given, valid for Django, and not already used (ignoring case; it is saved in lower case); the email is given, valid, and not already used (ignoring case).
- **The email goes out after the transaction commits** (`transaction.on_commit`), never inside it, so a failed send cannot undo the user and a rolled-back user never gets an email. If sending fails, the user still exists, the failure is logged, and an Admin uses `resend_invite`.
- **The site address.** The invite is sent from a service, which has no web request to take the address from, so links are built from the `SITE_URL` setting. Set it to the public address in every deployed environment.
- **The invite link** uses Django's one-time token for the user. It stops working when the password is set, and expires after `PASSWORD_RESET_TIMEOUT`, which V1 sets to 24 hours (`86400`; Django's default is 3 days). That one setting also covers normal password-reset links, because Django has a single timeout for both. The invite email says how long the link works. Every link sent stays valid until the password is set or its own 24 hours end, so a forwarded or leaked link is usable for at most that long; an Admin can resend at any time. Setting the password through it is what **verifies the email address**: only someone who can read that mailbox can do it.
- **Welcome page.** The link opens a dedicated welcome page (`users:welcome`, its own templates), not the password-reset pages. It runs Django's confirm view (token check and password validators are Django's), then sends the person to the login page with a message. If the link is expired or already used, the page says "ask your Admin to send a new invite", because the person cannot use "Forgot password": Django's reset form skips users who have an unusable password.
- **A deactivated account** can still set a password through an unexpired link, but cannot sign in. No extra check is made on the welcome page.
- Needs no `request_key` (§2.4.6): the unique username and email already refuse a duplicate.
- Atomic + audited: action `CREATE`, entity `USER`; the audit data holds the username, email and names, never a token or password.

**`resend_invite(target_user_id, user)`**
- **Permission:** `users.manage_users`
- Sends the invite email again to a user who has not set a password yet. Earlier links stay valid until the password is set or they expire.
- **Preconditions:** the user exists, is active, and still has an unusable password. A user who already has a password is refused: they use "Forgot password" instead.
- The email is sent after commit, as in `create_user`. Atomic + audited: action `UPDATE`, entity `USER`, with the note "invite resent".

**`update_user(target_user_id, changes, user)`**
- **Permission:** `users.manage_users`
- `changes` is a `UserChanges` (§1.3.3); a key that is left out is not changed. It fixes typos made when a user was invited.
- **Preconditions:** the user exists and is active; `changes` names at least one field and changes at least one value (an update that changes nothing is refused). `first_name` and `last_name` can be changed at any time. `username` and `email` can be changed **only while the invite is pending** (the user has not set a password yet); after that they are refused. A new username is saved in lower case and must be valid and unique ignoring case; a new email must be valid and unique ignoring case.
- **If the email changed,** a new invite is sent to the new address after commit (§3.2 `create_user`). Django puts the email into the invite token, so every link sent to the old address stops working at once. A change to the username or names sends no email.
- Atomic + audited: action `UPDATE`, entity `USER`, with one `{"field": {"from": x, "to": y}}` entry per changed field, built by `audit.services.field_changes` (§8.1, §8.2).

**`assign_user_permissions(target_user_id, group_id, action, user)`**
- **Permission:** `users.manage_users`
- Adds a role to a user, or removes one from a user (`action` is `ADD` or `REMOVE`), one role at a time. A user can hold several roles and gets the combined permissions of all of them.
- **Preconditions:** the user and the role exist; the user is active; **a role can be added only to a user who has already set a password** (an invite that is still pending can hold no role, so a wrong mailbox can never receive access); adding a role the user already has, or removing one the user does not have, is refused; removing `Admin` is refused unless another **active** user holds it.
- Atomic + audited (the audit entry names the role and the action).

**`deactivate_user(target_user_id, user)`**
- **Permission:** `users.manage_users`
- Disables login without deleting the account, preserving referential integrity of every historical record that points at it.
- **Preconditions:** the user is active; you cannot deactivate yourself; the last active `Admin` cannot be deactivated.
- Existing sessions of the deactivated user stop working, and so do their API tokens (§1.3.7).
- There is no `delete_user()` service in V1 — deletion is prohibited while historical relationships exist.
- Atomic + audited.

**`audit_user_session(user_id, action_type)`**
- **Permission:** none. Internal, called by the login/logout handlers.
- Records sign-ins and sign-outs. `action_type` is `LOGIN` or `LOGOUT` (§8.1). A sign-in by an inactive account (possible through the password-reset page, which gives no working session) is not recorded, and neither is a session that simply expires.
- Opens its own `transaction.atomic()` block, because no business service is wrapping it, and calls `audit.services.log_event()` with that user as both the acting user and the entity (`USER`).
- Failed sign-in attempts are not written to `AuditLog`. They go to standard Python logging, like permission denials (§3.4.2), with the typed username and never the password. Viewing screens is not audited.

### 3.3 Derived values
None — `users` computes no business figures.

### 3.4 Permissions & Roles

**In short:** Django gives every model four built-in permissions (`add`, `change`, `delete`, `view`). We add a few custom ones for actions that are not plain create/edit, such as `confirm_sale`. Permissions are bundled into **roles** (Django Groups). A user can be given several roles and holds the combined permissions of all of them. Before doing anything, every service asks one question: "does this user hold this permission?"

Roles are created by one setup step (a management command) that can be run again at any time. It creates whatever is missing and makes each role hold exactly the permissions listed below, so every environment gets identical roles and a later release can add permissions just by running it again. It never changes which users hold which roles. The Admin role is a normal group that holds every permission below, so it picks up new permissions automatically. The command is `setup_roles`, and each deploy runs it straight after the database migrations. It can only grant permissions of models that exist, so while the system is being built, each build step adds its own lines to the list.

#### 3.4.1 `authorize(user, perm, obj=None)` (`users/services.py`)
- **Purpose:** the single permission check that every user-facing mutating service calls as its first line.
- **Behavior:** returns nothing if allowed. Raises Django's `PermissionDenied` if the user is inactive or does not hold `perm`. (A user with an unusable password cannot log in, so they never reach a service.)
- **`perm`** is written `<app>.<codename>`, for example `sales.confirm_sale`.
- **`obj`** is accepted but **ignored in V1**. It is there so record-level rules can be added later (§3.4.7). V1 must call Django's `has_perm` without the object, because Django's default backend answers "no" whenever an object is passed.
- Read-only helper: no transaction, no audit entry.

#### 3.4.2 What happens on denial
- The service raises `PermissionDenied`. The view turns it into a 403 page. Validation errors are a different exception and become form messages.
- Denials are recorded with standard Python logging (user, permission, service name). They are not written to `AuditLog`, which stays a record of successful mutations only.

#### 3.4.3 Custom permissions
Defined with `Meta.permissions` on the named model. Everything not listed here uses Django's standard `add_*` / `change_*` / `view_*` permissions.

| Permission | Defined on | Meaning |
|---|---|---|
| `users.manage_users` | `User` | invite users, resend invites, correct invite details, assign roles, deactivate users |
| `farm.record_mortality` | `MortalityRecord` | record bird deaths |
| `farm.quarantine_stock` | `QuarantineEvent` | start a quarantine |
| `farm.release_quarantine` | `QuarantineEvent` | release birds from quarantine |
| `farm.adjust_stock` | `BirdMovement` | manual stock corrections |
| `farm.place_birds` | `BirdMovement` | put birds into a batch |
| `farm.void_placement` | `BirdMovement` | take a placement back |
| `farm.void_mortality` | `MortalityRecord` | void a mortality that was recorded by mistake |
| `sales.confirm_sale` | `Sale` | confirm a draft sale (consumes stock) |
| `sales.cancel_sale` | `Sale` | cancel a sale |
| `sales.record_return` | `SaleReturn` | record birds coming back from a customer |
| `sales.void_return` | `SaleReturn` | void a return that was recorded by mistake |
| `sales.record_adjustment` | `SaleAdjustment` | lower what a customer owes (no money moves) |
| `sales.void_adjustment` | `SaleAdjustment` | void an adjustment that was recorded by mistake |
| `sales.record_opening_balance` | `CustomerOpeningBalance` | record what a customer already owed on the day of the move from Excel |
| `sales.void_opening_balance` | `CustomerOpeningBalance` | void an opening balance that was recorded by mistake |
| `finance.set_lock_date` | `PeriodLock` | set or move the lock date |
| `finance.execute_transfer` | `Transfer` | move money between accounts |
| `finance.record_refund` | `Payment` | pay money back to a customer |
| `finance.void_payment` | `Payment` | void a payment or refund that was recorded by mistake |
| `finance.void_expense` | `Expense` | void an expense that was recorded by mistake |
| `finance.void_transfer` | `Transfer` | void a transfer that was recorded by mistake |

#### 3.4.4 Roles

| Role | Purpose |
|---|---|
| Admin | Everything, including users and roles |
| Farm Manager | All farm actions: products, batches, adjustments, releasing quarantine, voiding mortality |
| Farm Staff | Day-to-day farm recording: mortality and starting quarantine |
| Sales Manager | All sales actions, including confirm, cancel, returns (and voiding them), refunds, sale adjustments (and voiding them), and opening balances (and voiding them) |
| Sales Staff | Customers, draft sales, sale items, recording customer payments. Cannot confirm or cancel |
| Accountant | Expenses, transfers, financial accounts, refunds, voiding payments, refunds, expenses and transfers, and setting the lock date |
| Viewer | Read-only, including the audit log |

**Roles combine.** A person who does two jobs gets both roles, and holds exactly the permissions of the two together, nothing more. Combining roles can also remove a safeguard that the split was meant to give. For example, Sales Staff plus Accountant could record a payment and also void it. Which roles a person gets is the Admin's decision, and every change is audited.

#### 3.4.5 Service-to-permission matrix

| Service | Permission | Roles granted |
|---|---|---|
| `create_user` | `users.manage_users` | Admin |
| `resend_invite` | `users.manage_users` | Admin |
| `update_user` | `users.manage_users` | Admin |
| `assign_user_permissions` | `users.manage_users` | Admin |
| `deactivate_user` | `users.manage_users` | Admin |
| `create_customer` | `crm.add_customer` | Admin, Sales Manager, Sales Staff |
| `update_customer` | `crm.change_customer` | Admin, Sales Manager, Sales Staff |
| `create_product` | `farm.add_product` | Admin, Farm Manager |
| `update_product` | `farm.change_product` | Admin, Farm Manager |
| `create_batch` | `farm.add_batch` | Admin, Farm Manager |
| `update_batch` | `farm.change_batch` | Admin, Farm Manager |
| `change_batch_status` | `farm.change_batch` | Admin, Farm Manager |
| `place_birds` | `farm.place_birds` | Admin, Farm Manager |
| `void_placement` | `farm.void_placement` | Admin, Farm Manager |
| `adjust_stock` | `farm.adjust_stock` | Admin, Farm Manager |
| `record_mortality` | `farm.record_mortality` | Admin, Farm Manager, Farm Staff |
| `void_mortality` | `farm.void_mortality` | Admin, Farm Manager |
| `quarantine_stock` | `farm.quarantine_stock` | Admin, Farm Manager, Farm Staff |
| `release_quarantine` | `farm.release_quarantine` | Admin, Farm Manager |
| `create_draft_sale` | `sales.add_sale` | Admin, Sales Manager, Sales Staff |
| `add_sale_item` | `sales.change_sale` | Admin, Sales Manager, Sales Staff |
| `update_sale_item` | `sales.change_sale` | Admin, Sales Manager, Sales Staff |
| `update_draft_sale` | `sales.change_sale` | Admin, Sales Manager, Sales Staff |
| `remove_sale_item` | `sales.change_sale` | Admin, Sales Manager, Sales Staff |
| `confirm_sale` | `sales.confirm_sale` | Admin, Sales Manager |
| `cancel_sale` | `sales.cancel_sale` | Admin, Sales Manager |
| `record_return` | `sales.record_return` | Admin, Sales Manager |
| `void_return` | `sales.void_return` | Admin, Sales Manager |
| `record_sale_adjustment` | `sales.record_adjustment` | Admin, Sales Manager |
| `void_sale_adjustment` | `sales.void_adjustment` | Admin, Sales Manager |
| `record_opening_balance` | `sales.record_opening_balance` | Admin, Sales Manager |
| `void_opening_balance` | `sales.void_opening_balance` | Admin, Sales Manager |
| `record_customer_payment` | `finance.add_payment` | Admin, Sales Manager, Sales Staff |
| `record_opening_balance_payment` | `finance.add_payment` | Admin, Sales Manager, Sales Staff |
| `record_refund` | `finance.record_refund` | Admin, Sales Manager, Accountant |
| `void_payment` | `finance.void_payment` | Admin, Accountant |
| `void_expense` | `finance.void_expense` | Admin, Accountant |
| `void_transfer` | `finance.void_transfer` | Admin, Accountant |
| `record_expense` | `finance.add_expense` | Admin, Accountant |
| `execute_transfer` | `finance.execute_transfer` | Admin, Accountant |
| `set_lock_date` | `finance.set_lock_date` | Admin, Accountant |
| `create_financial_account` | `finance.add_financialaccount` | Admin, Accountant |
| `update_financial_account` | `finance.change_financialaccount` | Admin, Accountant |
| `deactivate_financial_account` | `finance.change_financialaccount` | Admin, Accountant |

**Internal functions with no permission check** (called only by other services, never by views): `post_bird_movement`, `acquire_batch_lock`, `acquire_period_lock`, `acquire_account_lock`, `acquire_sale_lock`, `acquire_opening_balance_lock`, `start_quarantine`, `void_quarantine`, `audit.log_event`, `audit_user_session`. `common/test_wiring.py` checks this list against the code: every other public service must start with `authorize()`, and these may be imported only by the services named for them. The permission sits on the outer action. For example, `confirm_sale` requires `sales.confirm_sale`, and the stock movement it posts internally does not need a second permission. This is what stops Sales Managers needing direct ledger-write rights. `record_return` and `void_return` work the same way: they post stock movements and change quarantine internally, so the person recording or voiding a return does not need any farm permission. Voiding is deliberately given to fewer roles than recording: the people who record customer money (Sales Staff) cannot erase it, and only Admin and Accountant can void a payment, refund, expense or transfer. Voiding a mortality is limited to Admin and Farm Manager.

#### 3.4.6 Looking at data (screen-level checks)
Permissions to **look** at things are Django's built-in `view_*` permissions (`view_sale`, `view_batch`, and so on). They are checked by the view layer (each app's `views.py`) before a screen is shown, using Django's own `permission_required`, not by services. The demo screens and the API use one shared helper for this check (§1.3.4).

Why here: services read across apps internally (for example `crm` reads sales totals to compute a customer balance). If those internal reads required `view_sale`, a Sales Staff member opening a customer's balance would be blocked just because of how the code is organized. Users only ever see data through screens, so checking at the screen loses no protection.

| Role | May view |
|---|---|
| Admin | Everything |
| Farm Manager, Farm Staff | Products, batches, stock movements, mortality, quarantine |
| Sales Manager, Sales Staff | Customers, sales, returns, adjustments, opening balances, payments and refunds, products, batches (to see available stock), and financial accounts (to choose one when taking a payment; the picker shows name and type, never balances) |
| Accountant | Finance (accounts, transactions, payments and refunds, expenses, transfers), sales, returns, adjustments, opening balances, customers, products, batches |
| Viewer | Everything, including the audit log |

The audit log is viewable by Admin and Viewer only.

#### 3.4.7 Later: record-level scoping (not built in V1)
V1 has no per-branch or per-owner rules, and nothing in V1 blocks adding them. When needed, `authorize` gets a custom permission backend that understands the record, and service call sites pass the record they are acting on as `obj`. Because each service has exactly one `authorize` line at the top, the change stays contained. Fields such as `branch` can be added to models later without redesign.

---

## 4. `crm` App

*Client data, lead lifecycle, and aggregated client financial interactions.*

### 4.1 Data Model

**`Customer`**

| Field | Type | Notes |
|---|---|---|
| name | CharField | required, not blank, 120 characters at most |
| phone | CharField | optional. Saved in one form, `+` then the country code and number, for example `+2348012345678` (rules below). Unique when given |
| email | EmailField | optional. Unique when given (ignoring case) |
| address | TextField | — |
| notes | TextField | — |
| user_account | OneToOneField → `users.User` | nullable, `PROTECT` — links an offline customer profile to a future storefront account without duplicating data. Unused in V1 |
| created_at / updated_at | DateTimeField | auto |

A missing phone or email is stored as `NULL`, never as empty text, so any number of customers can have none.

**Phone rules.** Spaces, dots, hyphens and brackets are removed. Then: a leading `+` is kept; a leading `00` becomes `+`; a single leading `0` becomes `+234`; a number starting `234` gets a `+`; any other number without `+` is refused, because its country is unknown. A `0` straight after `+234` is dropped (`+234 (0)801...`). What follows `+` must be 8 to 15 digits and not start with `0`.

Relationship: `Customer 1 ─── N Sale` (FK lives on `sales.Sale`).

### 4.2 Derived Properties (not stored)

- **`total_purchases`** = `SUM(sale.effective_total for sale in customer's sales where status == CONFIRMED)`. This is the value of the sales after refunds and adjustments (§6.2).
- **`total_paid`** = `SUM(sale.net_paid for the same sales)`. This is money received minus money refunded.
- **Sales part of the balance** = `total_purchases − total_paid`. This always equals `SUM(sale.total − sale.amount_paid − sale.amount_adjusted)`: a refund lowers both figures by the same amount, so it never creates a new debt, while an adjustment lowers what the customer owes.
- **`opening_owed`** = `SUM(amount of the customer's POSTED opening balances)` and **`opening_paid`** = `SUM(amount_paid of those opening balances)` (§6.2). An opening balance is what the customer already owed on the day of the move from Excel. It is not a purchase, so it is kept out of `total_purchases` and `total_paid`.
- **The customer's `outstanding_balance`** therefore = `(total_purchases − total_paid) + (opening_owed − opening_paid)`, which is the sum of every sale's `outstanding_balance` plus every opening balance's `outstanding_balance`.

**Selectors** (`crm/selectors.py`, §1.3.2): `customer_figures(customer_id)` gives all of the above as one `CustomerFigures` (`total_purchases`, `total_paid`, `sales_balance`, `opening_owed`, `opening_paid`, `opening_balance`, `outstanding_balance`; `NotFound` for an unknown customer), and `customer_figures_many(customer_ids)` gives them for a whole page of customers in at most ten queries; an id that is not a customer is left out. `customer_list(search, page, page_size)` gives one page of customers by name (a `Page` of `CustomerRow`; `search` matches part of the name, phone or email, ignoring capitals, and a phone typed the local way, `08012345678`, finds the stored `+2348012345678`), and `get_customer(customer_id)` gives one customer's stored details (`CustomerInfo`; `NotFound` for an unknown one). Both take the four sums from `sales.selectors.customer_sales_totals` / `customer_sales_totals_many` (§6.2) and only apply the formulas.

`crm` never queries `sales`/`finance` tables directly to compute these — it calls into `sales.selectors` (§6.2), which is what keeps the "no cross-app direct model access" rule intact for reads as well as writes.

### 4.3 Services (`crm/services.py`)

**`create_customer(data, user)`**
- **Permission:** `crm.add_customer`
- `data` is a `CustomerData` (§1.3.3). Atomically initializes a `Customer` row from it and dispatches an audit log entry in the same transaction.
- **Preconditions:** `name` is given; `phone` and `email`, when given, are valid and not used by another customer. A duplicate is refused with a message that names the existing customer, so staff use that customer instead of making a second one.
- Atomic + audited.

**`update_customer(customer_id, changes, user)`**
- **Permission:** `crm.change_customer`
- `changes` is a `CustomerChanges` (§1.3.3). Updates the given fields, under the same rules as `create_customer`; `changes` is used to build the audit diff (`{"field": {"from": x, "to": y}}`) computed inside the same transaction as the write, with `audit.services.field_changes` (§8.2).
- **Preconditions:** the customer exists; `changes` changes at least one value (an update that changes nothing is refused). A `phone` or `email` sent as `None` or blank is cleared.
- Locks the customer row first, so the recorded old values are the ones replaced.
- Atomic + audited.

There is no customer-deletion service — customers with sales history are never removed; an `active`/archived flag can be added later without changing this contract.

---

## 5. `farm` App

*Product catalog, batches, biological events (mortality, quarantine), and the core bird-movement ledger.*

This is the largest app — it owns the physical/production side of the business and is the **sole authority** over anything that changes how many birds exist or are available.

> **Inventory, defined:** not a stored count. It's a ledger of signed bird-movement events. "How many are available right now" is always a derived read, computed from the ledger plus active quarantine — never a field written to directly by anything outside `farm`'s own service layer. The ledger counts whole birds only. Weight is never part of it: when birds are sold by weight, the weight belongs to the sale line (§6.1), not to stock.

### 5.1 Data Models

**`Product`**

| Field | Type | Notes |
|---|---|---|
| name | CharField | required, not blank, 120 characters at most |
| sku | CharField | optional. Trimmed and saved in capitals; letters, digits, hyphen and underscore only; 40 characters at most. Unique (ignoring case) when given. Can be set, changed or cleared at any time, and every change is audited |
| is_active | BooleanField | default true |
| created_at | DateTimeField | auto |

Hard deletion is blocked if referenced by any historical record (`on_delete=PROTECT`) — deactivate via `is_active` instead.

A missing `sku` is stored as `NULL`, never as empty text, so any number of products can have none. Nothing in the system points at a product by its `sku`: sales and batches use the product's id, so changing a `sku` cannot break a record. It can still matter outside the system (printed labels, spreadsheets, and later a storefront or chat bots), so it should be locked, or changed only with care, when those arrive (§9.4).

A `Product` is something the farm sells. Feed and medicine are not products; they get their own records when they are added (§9.4).

**`Batch`**

| Field | Type | Notes |
|---|---|---|
| code | CharField | required. Letters, digits, hyphen and underscore only (same rule as `sku`); saved in capitals; 40 characters at most; unique (ignoring case) |
| product | ForeignKey → `Product` | required, `PROTECT` |
| start_date | DateField | required. Not after today, unless the batch is `PLANNED` (§2.4.2) |
| expected_quantity | PositiveIntegerField | nullable, `1` to `1,000,000`. A planning note only (birds the farmer expects). It is not stock: birds enter a batch only by `PLACEMENT` movements |
| status | Choices | `PLANNED`, `ACTIVE`, `COMPLETED`, `CANCELLED`; default `ACTIVE`. Allowed changes in §2.4.3. Only an `ACTIVE` batch can be sold from |
| notes | TextField | — |
| created_at | DateTimeField | auto |

**`BirdMovement`** *(the bird-movement ledger)*

| Field | Type | Notes |
|---|---|---|
| batch | ForeignKey → `Batch` | `related_name="movements"` |
| quantity | IntegerField | signed, nonzero. `+1000` placement, `-20` sale, `-5` mortality |
| type | Choices | `PLACEMENT`, `PLACEMENT_REVERSAL`, `SALE`, `SALE_REVERSAL`, `RETURN`, `RETURN_REVERSAL`, `MORTALITY`, `MORTALITY_REVERSAL`, `ADJUSTMENT` |
| reference_id | PositiveIntegerField | link to the record that caused the movement. Which record it is depends on `type` (table below) |
| date | DateField | required. The business date of the event, given by the calling service (table below). It is different from `created_at`, the moment the row was written. Stock reports for a past date use `date` |
| request_key | UUIDField | nullable, unique. Used only by manual `adjust_stock` entries (§2.4.6) |
| notes | TextField | — |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |

No `updated_at` — rows are immutable after posting. Corrections are compensating entries (e.g. `+5` reversing a mistaken `-5`), never edits to the original row.

What each movement type means:

| `type` | Sign | `reference_id` points to | Posted by |
|---|---|---|---|
| `PLACEMENT` | + | — | `place_birds`, and `create_batch` when given birds |
| `PLACEMENT_REVERSAL` | − | the `PLACEMENT` movement | `void_placement` |
| `SALE` | − | the `SaleItem` | `sales.confirm_sale` |
| `SALE_REVERSAL` | + | the `SaleItem` | `sales.cancel_sale` |
| `RETURN` | + | the `SaleReturnItem` | `sales.record_return` |
| `RETURN_REVERSAL` | − | the `SaleReturnItem` | `sales.void_return` |
| `MORTALITY` | − | the `MortalityRecord` | `record_mortality` |
| `MORTALITY_REVERSAL` | + | the `MortalityRecord` | `void_mortality` |
| `ADJUSTMENT` | + or − | — | `adjust_stock` |

`SALE_REVERSAL`, `RETURN`, `RETURN_REVERSAL` and `MORTALITY_REVERSAL` are separate types (not `ADJUSTMENT`) so that `reference_id` always means one clear thing for a given type, and so reports can tell manual corrections apart from cancelled sales, returned birds and voided mortality.

What `date` holds for each type: `PLACEMENT` the date given to `place_birds` (the batch `start_date` when `create_batch` posts it); `SALE` the sale `date`; `RETURN` the return `date`; `MORTALITY` the mortality `date`; `ADJUSTMENT` the date given to `adjust_stock` (default today); `SALE_REVERSAL`, `RETURN_REVERSAL` and `MORTALITY_REVERSAL` and `PLACEMENT_REVERSAL` today.

**`QuarantineEvent`** *(an append-only ledger, like `BirdMovement`)*

| Field | Type | Notes |
|---|---|---|
| batch | ForeignKey → `Batch` | required |
| type | Choices | `START`, `RELEASE`, `DIED`, `DIED_REVERSAL`, `VOID` |
| quantity | PositiveIntegerField | `> 0` |
| origin | ForeignKey → `QuarantineEvent` (itself) | empty for `START`. Required for `RELEASE`, `DIED`, `DIED_REVERSAL` and `VOID`, and must point to a `START` event of the same batch |
| date | DateField | required. Follows the farm-event date rule (§2.4.2). A `START` made by a return uses the return date, a `DIED` uses the mortality date, a `DIED_REVERSAL` and a `VOID` use today |
| reason | TextField | filled on `START`, e.g. "Returned: sale S-0042" |
| reference_id | PositiveIntegerField | nullable. On a `START` created by a return, and on the `VOID` that cancels it: the `SaleReturnItem`. On `DIED` and `DIED_REVERSAL`: the `MortalityRecord`. Required on `DIED`, `DIED_REVERSAL` and `VOID`, empty on `RELEASE` |
| request_key | UUIDField | nullable, unique. Used only by a manual `START` and by `RELEASE` (§2.4.6) |
| notes | TextField | — |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |

How it works: each `START` is one quarantine incident. Birds leave an incident in one of three ways: a `RELEASE` (back to sellable stock), a `DIED` event, or a `VOID` (the whole incident was recorded by mistake, so those birds are removed from stock instead). If a death from quarantine is voided, a `DIED_REVERSAL` puts those birds back into the same incident. Each points back to its `START` through `origin`. Birds still in quarantine from an incident = the `START` quantity plus every `DIED_REVERSAL`, minus every `RELEASE`, `DIED` and `VOID` pointing at it, and this can never go below zero. Rows are never edited. There is no `status` and no `end_date`: both are derived. A partial release is simply another `RELEASE` event.

**`MortalityRecord`**

| Field | Type | Notes |
|---|---|---|
| batch | ForeignKey → `Batch` | required |
| quantity | PositiveIntegerField | `1` to `1,000,000` |
| date | DateField | required. Follows the farm-event date rule (§2.4.2) |
| cause | TextField | nullable, 500 characters at most |
| cause_category | Choices | `DISEASE`, `HEAT`, `INJURY`, `UNKNOWN`, `OTHER`; default `UNKNOWN`. Gives reports something to group by, so the cause is never only free text |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |
| request_key | UUIDField | nullable, unique (§2.4.6) |
| status | Choices | `POSTED`, `VOIDED`; default `POSTED` |
| voided_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when voided |
| voided_at | DateTimeField | nullable; set when voided |
| void_reason | TextField | nullable; required when voided |

### 5.2 Derived Properties (not stored)

- **`live_quantity`** = `SUM(movement.quantity for movement in batch.movements)`
- **`quarantined_quantity`** (birds in quarantine right now) = `SUM(START quantities) + SUM(DIED_REVERSAL quantities) − SUM(RELEASE quantities) − SUM(DIED quantities) − SUM(VOID quantities)` over the batch's quarantine events
- **`available_quantity`** = `live_quantity − quarantined_quantity`
  - **Invariant: must never fall below zero.** Every caller that consumes this figure (`confirm_sale` in `sales`, `quarantine_stock` and `record_mortality` here) validates against it, under a row lock, before writing.
- **`quarantine_remaining(start_event)`** (birds still in quarantine from one incident) = `start_event.quantity + SUM(DIED_REVERSAL) − SUM(quantity of the RELEASE, DIED and VOID events whose origin is start_event)`. Never below zero.
- **Quarantine totals** (reporting): `total_quarantined = SUM(START) − SUM(VOID)`, `total_released = SUM(RELEASE)`, `total_died_in_quarantine = SUM(DIED) − SUM(DIED_REVERSAL)`.
- **`mortality_rate`** = `SUM(mortality_record.quantity for POSTED records of the batch) / birds_placed` — reporting only, never used in a validation path. Voided mortality records are ignored. `birds_placed` = `SUM(quantity)` of the batch's `PLACEMENT` and `PLACEMENT_REVERSAL` movements; it is 0 for a batch with none, and then the rate is `0.0000`. It is a fraction, not a percentage (`0.0125` means 1.25%), rounded half up to 4 decimal places. Deaths from quarantine count, because they are mortality records too.
- **Bulk versions** (`farm/selectors.py`, §1.3.2): `batch_figures(batch_ids)` gives `live_quantity`, `quarantined_quantity`, `available_quantity` and `mortality_rate` for every batch asked for, in four queries (`BatchFigures`); `quarantine_totals(batch_id)` and `quarantine_totals_many(batch_ids)` give the three quarantine totals above (`QuarantineTotals`); `quarantine_remaining_many(start_event_ids)` gives `quarantine_remaining` for a list of incidents.

### 5.3 Services (`farm/services.py`)

**`post_bird_movement(batch_id, signed_qty, move_type, reference_id, date, user, notes=None, request_key=None)`**
- **Permission:** none. Internal, callable only from other services (`farm`, `sales`), never from views.
- The **sole secure gateway** for mutating flock size. No app — including `sales` — ever calls `BirdMovement.objects.create()` directly; this function is the only permitted write path, and that restriction is enforced by code convention/review, not just documentation.
- `date` is the business date of the event, given by the calling service (the table in §5.1 says which).
- `request_key` is passed only by `adjust_stock`, which stores it on the movement (§5.1, `request_key`). Every other caller leaves it empty.
- **Checks before writing:** it is running inside a transaction; the batch exists; `signed_qty` is not zero and within `MAX_QTY`; the sign matches `move_type`; `reference_id` is given for every type except `PLACEMENT` and `ADJUSTMENT`, and empty for those two.
- **Check after writing:** the batch's `available_quantity` is still `>= 0`, otherwise it raises `Conflict` (`insufficient_stock`) and the whole transaction rolls back. This is the last line of defence for stock. Callers therefore post their steps in an order that never passes through a negative figure (for example, a mortality from quarantine writes its `DIED` event before its movement).
- Atomic + audited.

**`acquire_batch_lock(batch_id)`**
- **Permission:** none. Internal, callable only from other services.
- Executes a `select_for_update()` query on the target batch inside the caller's transaction.
- Purpose: prevents racing double-allocations or overselling under concurrent requests. Called by any service that is about to check-then-consume `available_quantity` (`confirm_sale` in `sales`, `quarantine_stock` here) — the lock, the check, and the write all happen inside one transaction so no second request can slip in between the check and the write.
- Refuses to run outside a transaction (§2.4.5).

**`create_batch(product_id, code, initial_qty, start_date, user, notes=None, status="ACTIVE", expected_quantity=None)`**
- **Permission:** `farm.add_batch`
- **Preconditions:** the product exists and is active; `code` is given, uses only letters, digits, hyphen and underscore (40 characters at most), and is not already used (ignoring case); `initial_qty` is empty or `1 <= initial_qty <= 1,000,000`; `expected_quantity` is empty or in the same range; `status` is `ACTIVE` or `PLANNED`; `start_date` follows §2.4.2 (a future date needs `PLANNED`). Birds can be given only if the batch has started (`batch_not_started` otherwise).
- **(Atomic)** Creates the `Batch` row → if `initial_qty` is given, calls `post_bird_movement(type=PLACEMENT, quantity=+initial_qty, date=start_date)` → logs to `audit`.
- A batch holds no birds until a `PLACEMENT` is posted. Nothing can be sold from a `PLANNED` batch.

**`update_batch(batch_id, changes, user)`**
- **Permission:** `farm.change_batch`
- `changes` is a `BatchChanges`: `product_id`, `code`, `start_date`, `notes`, `expected_quantity`. A key left out is not changed; an unknown key is refused. Nothing changed is refused (`nothing_to_change`). Status has its own service.
- **(Atomic & Locked)** A `COMPLETED` or `CANCELLED` batch is refused (`batch_closed`). The product can change only while the batch has no bird movement and no confirmed sale (`product_locked`). The code follows the `create_batch` rule. An `ACTIVE` batch cannot get a future start. The new `start_date` is refused (`start_date_after_activity`, on `start_date`) if any event still standing on the batch is dated before it: a placement not voided, an adjustment, a death, a sale, a return or a quarantine start (a voided event and its reversal are ignored). The message gives the earliest date; the user voids those events first, or picks that date or earlier. Moving the start earlier is always allowed. Logs the changed fields to `audit`.

**`place_birds(batch_id, qty, date, user, notes=None, request_key=None)`**
- **Permission:** `farm.place_birds`
- **(Atomic & Locked)** The batch is not `COMPLETED` or `CANCELLED` (`batch_closed`) and has started (`batch_not_started`). `1 <= qty <= MAX_QTY`. `date` (default today) follows §2.4.2 and is not before the batch `start_date`. Posts a `PLACEMENT` movement. A batch may have several. Takes a `request_key` (§2.4.6).

**`void_placement(movement_id, reason, user)`**
- **Permission:** `farm.void_placement`
- **(Atomic & Locked)** The movement is a `PLACEMENT` (`not_a_placement`) that has no reversal yet (`already_voided`). `reason` is given. Posts a `PLACEMENT_REVERSAL` (the same number of birds, negative, `reference_id` = the placement's id, notes = the reason, dated today). If the batch's `available_quantity` is less than the placement, because some birds were sold, died or are in quarantine, it is refused (`placement_birds_gone`, with a plain message saying so) and nothing is written. Logs a `VOID` entry on the placement.

**Batches that have not started.** `adjust_stock`, `record_mortality` and `quarantine_stock` refuse a batch whose `start_date` is in the future (`batch_not_started`, a `Conflict`). Such a batch has no birds to correct, lose or quarantine.

**`quarantine_stock(batch_id, qty, reason, user, date=None, request_key=None)`**
- **Permission:** `farm.quarantine_stock`
- Checks the permission, then calls `start_quarantine` (below). This is the entry point for a manual quarantine from a screen. `date` defaults to today.

**`start_quarantine(batch_id, qty, reason, reference_id, date, user, request_key=None)`**
- **Permission:** none. Internal. Called by `quarantine_stock` (after its permission check) and by `sales.record_return`.
- **(Atomic & Locked)** Acquires the batch lock → validates `1 <= qty <= MAX_QTY`, `qty <= available_quantity`, `reason` is given, and `date` follows §2.4.2 → writes a `START` event → logs to `audit`.
- `reference_id` is empty for a manual quarantine, and the `SaleReturnItem` for returned birds.
- `request_key` is passed only by `quarantine_stock`, which stores it on the `START` (§2.4.6). `sales.record_return` leaves it empty.
- Does **not** create a `BirdMovement` — the birds are still physically alive, just temporarily unavailable for sale. This is what keeps `live_quantity` and `available_quantity` as two genuinely distinct figures.
- It exists so that a service can start a quarantine without calling another service's public entry point, and without the caller needing the `farm.quarantine_stock` permission.

**`void_quarantine(start_event_id, reference_id, user)`**
- **Permission:** none. Internal. Called only by `sales.void_return`.
- **(Atomic & Locked)** Runs inside the caller's transaction. Checks that the event is a `START` and is untouched (`quarantine_remaining == quantity`, so nothing has been released or has died) → writes a `VOID` event for the full quantity (`origin` = the `START`, `reference_id` = the `SaleReturnItem`, `date` = today) → logs to `audit`. If the incident is not untouched it refuses and nothing is written.
- Does not create a `BirdMovement`. The caller posts the matching `RETURN_REVERSAL` movement.

**`release_quarantine(start_event_id, qty, user, date=None, request_key=None)`**
- **Permission:** `farm.release_quarantine`
- **(Atomic & Locked)** Acquires the batch lock → checks that the event is a `START` → validates `qty > 0`, `qty <= quarantine_remaining(start_event)`, and that `date` (default today) follows §2.4.2 and is not before the date of the `START` → writes a `RELEASE` event with `origin = start_event` → logs to `audit`.
- Does not create a `BirdMovement` — those birds were already counted as live; release only changes the derived `available_quantity`.
- Partial releases need no special handling: each one is one more `RELEASE` event.

**`record_mortality(batch_id, qty, date, user, cause=None, cause_category="UNKNOWN", from_quarantine_id=None, request_key=None)`**
- **Permission:** `farm.record_mortality`
- **(Atomic & Locked)** Acquires the batch lock, checks `1 <= qty <= MAX_QTY`, that `cause_category` is one of the listed values, and that `date` follows §2.4.2, then one of two cases:
  - **Normal (birds that were not in quarantine):** validates `qty <= available_quantity`. Birds in quarantine are not counted here. If the dead birds were in quarantine, use the option below, so that quarantine and stock stay correct.
  - **From quarantine (`from_quarantine_id` is the `START` event):** validates that the event is a `START` **on this same batch** (a quarantine incident of another batch is refused), that `date` is not before the `date` of the `START` (birds cannot die in quarantine before it began), and that `qty <= quarantine_remaining(start_event)`.
- In both cases: creates the `MortalityRecord` → if from quarantine, writes the `DIED` event first (`origin` = the `START`, `reference_id` = the mortality record, `date` = the mortality date) → calls `post_bird_movement(type=MORTALITY, quantity=-qty, reference_id=mortality_record.id, date=date)` → logs to `audit`. Everything is one transaction. The `DIED` event goes first so that stock never passes through a negative figure.
- Effect on stock: a normal mortality lowers `live_quantity` and `available_quantity`. A mortality from quarantine lowers `live_quantity` and `quarantined_quantity` by the same amount, so `available_quantity` does not change.
- The limit is the available stock (or the chosen quarantine incident), not the live stock. This stops dead birds being counted twice.

**`void_mortality(mortality_id, reason, user)`**
- **Permission:** `farm.void_mortality`
- Voids a mortality that was recorded by mistake (for example 50 typed instead of 5). To correct it, void it and record the right one.
- **Preconditions:** the `MortalityRecord` is `POSTED`; `reason` is given; if the mortality was recorded from quarantine, its birds go back into that same incident (see below).
- **(Atomic & Locked)**
  1. Acquires the batch lock and checks the preconditions.
  2. Calls `post_bird_movement(type=MORTALITY_REVERSAL, quantity=+qty, reference_id=mortality_record.id, date=today)`.
  3. If the record has a `DIED` event, writes a `DIED_REVERSAL` event (same `origin`, same quantity, `reference_id` = the record, dated today) and logs it. The movement goes first, so stock never passes through a negative figure.
  4. Marks the record `VOIDED` and fills `voided_by`, `voided_at`, `void_reason`.
  5. Logs to `audit` (action `VOID`).
- **Effect:** a normal mortality: `live_quantity` and `available_quantity` go back up by `qty`. From quarantine: `live_quantity` goes up by `qty` and the birds are back in the incident (`quarantined_quantity` up by `qty`, `available_quantity` unchanged). The `DIED` event stays as history. `mortality_rate` ignores the record.

**`create_product(name, user, sku=None)`**
- **Permission:** `farm.add_product`
- Creates a `Product` with `is_active=True`. `name` is given. `sku` is optional: when given it follows the rules of §5.1 and is not used by another product (ignoring case). A duplicate is refused with a message that names the existing product.
- Atomic + audited.

**`update_product(product_id, changes, user)`**
- **Permission:** `farm.change_product`
- `changes` is a `ProductChanges` (§1.3.3). Updates `name`, `sku` and `is_active` (to deactivate or reactivate). A `sku` follows the same rules as in `create_product`, and one sent as `None` or blank is cleared. `changes` is used to build the audit diff, computed with `audit.services.field_changes`.
- **Preconditions:** the product exists; `changes` changes at least one value (an update that changes nothing is refused). Locks the product row first, so the recorded old values are the ones replaced.
- A deactivated product cannot be added to a sale or used for a new batch. Existing batches and sales are not affected.
- Atomic + audited.

**`change_batch_status(batch_id, new_status, user)`**
- **Permission:** `farm.change_batch`
- Moves a batch along the changes allowed in §2.4.3. `COMPLETED` and `CANCELLED` are final. Moving to `ACTIVE` needs a `start_date` not after today; moving to `COMPLETED` needs nothing left to sell (`available_quantity == 0`, nothing in quarantine); moving to `CANCELLED` needs that no confirmed sale uses the batch (refused with `batch_has_sales`). A change to the same status is refused.
- Status gates selling: only an `ACTIVE` batch can be sold from (`add_sale_item`, `confirm_sale`). Mortality, quarantine, returns and stock adjustments work on a batch in any status, once it has started.
- Atomic + audited.

**`adjust_stock(batch_id, signed_qty, reason, user, date=None, request_key=None)`**
- **Permission:** `farm.adjust_stock`
- Manual stock correction, such as a recount or a compensating entry.
- **(Atomic & Locked)** Acquires the batch lock → validates `signed_qty` is nonzero with an absolute value of at most `MAX_QTY`, `reason` is given, `date` (default today) follows §2.4.2, and that a negative adjustment would not push `available_quantity` below zero → calls `post_bird_movement(type=ADJUSTMENT)` with `reason` in the notes → logs to `audit`.

### 5.4 Explicitly excluded from V1
Health tracking (symptoms, treatments, diagnoses, medication) is out of scope. Only mortality and quarantine are tracked. This can be layered onto the same batch/movement architecture later without a redesign.

---

## 6. `sales` App

*Commercial order workflows, line-item valuation, and channels.*

### 6.1 Data Models

**`Sale`**

| Field | Type | Notes |
|---|---|---|
| sale_number | CharField | unique. Made by the system from the sale's own id when the draft is created (for example `S-000042`), never typed in and never reused |
| customer | ForeignKey → `crm.Customer` | required, `PROTECT` |
| date | DateField | empty while `DRAFT`. Given when the sale is confirmed (default today), under the rules of §2.4.2 |
| channel | Choices | `DIRECT`, `ONLINE`. `DIRECT` is the default for a sale entered by staff; `ONLINE` is for the future storefront. More values can be added later with one line and a migration. A sale is never edited after it is confirmed, so a sale entered as `DIRECT` stays `DIRECT` |
| status | Choices | `DRAFT`, `CONFIRMED`, `CANCELLED`. Allowed changes in §2.4.3 |
| discount | DecimalField | default `0.00`, `>= 0`, and never more than the subtotal |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |
| confirmed_at | DateTimeField | nullable; set when confirmed |
| cancelled_at | DateTimeField | nullable; set when cancelled |
| cancelled_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when cancelled |
| cancel_reason | TextField | nullable; required when cancelled |
| request_key | UUIDField | nullable, unique (§2.4.6) |

`status` (lifecycle: draft/confirmed/cancelled) is deliberately kept separate from **payment status** (derived from money — §6.2). They are never the same field. Refunds and returns follow the same idea: a sale can be partly refunded and partly returned, so these appear as derived labels (`refund_status`, `return_status`, §6.2) and never as extra values of `status`.

**`SaleItem`**

| Field | Type | Notes |
|---|---|---|
| sale | ForeignKey → `Sale` | `related_name="items"` |
| product | ForeignKey → `farm.Product` | required |
| batch | ForeignKey → `farm.Batch` | required; must belong to `product` (validated in the service, not DB-enforced) |
| quantity | PositiveIntegerField | `1` to `1,000,000` |
| unit_price | DecimalField | `>= 0`, at most 2 decimal places |
| created_at | DateTimeField | auto |

`line_total` (`quantity × unit_price`) is a derived property of the row, computed server-side — never trusted from client input even if the UI displays a proposed total. It is the only place a line's value is defined; the sale subtotal, every list and every report add up this one figure. `unit_price` is always stored on the line, whatever its source: typed in, or (later) pre-filled from a price list. A price list never changes a sale that already exists (§9.4).

**`SaleReturn`** *(one event of birds coming back from a customer; append-only apart from the void marker)*

| Field | Type | Notes |
|---|---|---|
| sale | ForeignKey → `Sale` | `related_name="returns"`, `PROTECT` |
| date | DateField | required. Follows the farm-event date rule (§2.4.2) and is not before the sale `date` |
| reason | TextField | required |
| notes | TextField | — |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |
| request_key | UUIDField | nullable, unique (§2.4.6) |
| status | Choices | `POSTED`, `VOIDED`; default `POSTED` |
| voided_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when voided |
| voided_at | DateTimeField | nullable; set when voided |
| void_reason | TextField | nullable; required when voided |

**`SaleReturnItem`**

| Field | Type | Notes |
|---|---|---|
| sale_return | ForeignKey → `SaleReturn` | `related_name="items"` |
| sale_item | ForeignKey → `SaleItem` | must belong to the same sale |
| quantity | PositiveIntegerField | `> 0`, and never more than the item's returnable quantity (§6.2) |

Returned birds always go back to the batch they were sold from (the sale item's batch). A voided return (`void_return`, §6.3) stays in history, marked `VOIDED`, and is ignored by every derived figure.

**`SaleAdjustment`** *(lowers what a customer owes, with no money moving. Never deleted or edited; the only change allowed is being voided.)*

| Field | Type | Notes |
|---|---|---|
| sale | ForeignKey → `Sale` | `related_name="adjustments"`, `PROTECT` |
| amount | DecimalField | `> 0`, and never more than the sale's outstanding balance when recorded |
| reason | Choices | `RETURNED_BIRDS`, `DAMAGE_WAIVED`, `DISCOUNT`, `OTHER` |
| sale_return | ForeignKey → `SaleReturn` | nullable, `related_name="adjustments"`. **Required** when `reason` is `RETURNED_BIRDS`; optional for the other reasons. Must belong to the same sale and be `POSTED` |
| notes | TextField | required: say what is being waived or credited, and why |
| date | DateField | set by the system (today), never typed in |
| request_key | UUIDField | nullable, unique (§2.4.6) |
| status | Choices | `POSTED`, `VOIDED`; default `POSTED`. Only `POSTED` adjustments count in any figure (§6.2) |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |
| voided_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when voided |
| voided_at | DateTimeField | nullable; set when voided |
| void_reason | TextField | nullable; required when voided |

What it is for: after birds come back, damage is waived, or a discount is agreed afterwards, the customer should owe less. A refund can't do that, because a refund only gives back money already paid, and a return moves no money. The adjustment does one thing: it lowers the sale's outstanding balance. No money moves, so it creates no financial transaction.

The link to a return is what makes it traceable. From a return you can list its adjustments (`sale_return.adjustments`), and from an adjustment you can see which return it was for. The link has no automatic effect: recording a return never creates an adjustment, and recording an adjustment never changes stock. A manager decides each one separately. An adjustment is also separate from a refund. A customer who has paid and then returns birds can get a refund, an adjustment for the part not yet paid, or both.

**`CustomerOpeningBalance`** *(what a customer already owed on the day of the move from Excel: one amount, with no birds and no sale. Never deleted or edited; the only change allowed is being voided.)*

| Field | Type | Notes |
|---|---|---|
| customer | ForeignKey → `crm.Customer` | `related_name="opening_balances"`, `PROTECT` |
| amount | DecimalField | `> 0`, at most 2 decimal places |
| date | DateField | set by the system (today), never typed in |
| notes | TextField | required, at least 3 characters: say where the figure comes from, for example "Excel balance, 3 unpaid sales, Sept to Oct" |
| request_key | UUIDField | nullable, unique (§2.4.6) |
| status | Choices | `POSTED`, `VOIDED`; default `POSTED`. Only `POSTED` rows count in any figure |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |
| voided_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when voided |
| voided_at | DateTimeField | nullable; set when voided |
| void_reason | TextField | nullable; required when voided |

What it is for: some customers owe money from sales made before the system existed. Those old sales stay in the Excel archive (§11), so the system holds only the amount owed, as one row per customer. A customer has at most one `POSTED` opening balance, so it cannot grow into a second way of selling on credit. To change a wrong amount, void it and record the right one, which is possible only while nothing has been paid against it.

It is not a sale. It moves no birds, never appears in a sale's figures, and is never revenue (§6.2, §7.4). Money paid toward it is a normal `Payment` row that points at the opening balance instead of a sale (§7.1). No refund, return or adjustment exists for an opening balance in V1 (§9.2).

### 6.2 Derived Properties (not stored)

Voided payments, refunds, returns and adjustments are ignored by every figure below: only `POSTED` rows count.

**Money**
- **`subtotal`** = `SUM(item.quantity × item.unit_price for item in sale.items)`
- **`total`** = `subtotal − discount` (the agreed amount of the sale)
- **`amount_paid`** = `SUM(payment.amount for POSTED payments of type PAYMENT)`
- **`amount_refunded`** = `SUM(payment.amount for POSTED payments of type REFUND)`
- **`net_paid`** = `amount_paid − amount_refunded`
- **`amount_adjusted`** = `SUM(adjustment.amount for POSTED adjustments)`
- **`effective_total`** = `total − amount_refunded − amount_adjusted` (what the sale is worth after refunds and adjustments)
- **`outstanding_balance`** = `effective_total − net_paid`. This always equals `total − amount_paid − amount_adjusted`, because the refunded amount appears in both parts and cancels out. A refund never creates a new debt. An adjustment lowers the balance without any money moving.
- **`payment_status`**: `UNPAID` if `outstanding_balance > 0` and `amount_paid == 0`; `PARTIAL` if `outstanding_balance > 0` and `amount_paid > 0`; `PAID` if `outstanding_balance == 0` and `amount_paid > 0`; `CLEARED` if `outstanding_balance == 0` and `amount_paid == 0` (everything was adjusted away and nothing was paid). V1 rejects overpayment and over-adjustment, so the balance never goes below zero.
- **`refund_status`**: `NONE` if `amount_refunded == 0`; `PARTIAL` if `0 < amount_refunded < amount_paid`; `FULL` if `amount_refunded == amount_paid` and `amount_paid > 0`.

- **Sales that are not `CONFIRMED`**: a `DRAFT` or `CANCELLED` sale always shows `outstanding_balance = 0` and `payment_status = NOT_APPLICABLE`. Money that moved earlier stays visible as history (`amount_paid`, `amount_refunded`), but no balance is owed on a sale that does not exist. A sale is cancelled only when `net_paid == 0` anyway (§6.3).

Worked example: sale ₦100,000, customer pays ₦100,000, then ₦20,000 is refunded for damage. `amount_paid` = 100,000, `amount_refunded` = 20,000, `net_paid` = 80,000, `effective_total` = 80,000, `outstanding_balance` = 0, `payment_status` = `PAID`, `refund_status` = `PARTIAL`.

Second example: sale ₦100,000, nothing paid, and the customer returns all the birds. A manager records an adjustment of ₦100,000 (reason `RETURNED_BIRDS`, linked to the return). `amount_adjusted` = 100,000, `effective_total` = 0, `outstanding_balance` = 0, `payment_status` = `CLEARED`.

**Opening balances** (only `POSTED` payments count; a `VOIDED` opening balance counts as nothing)
- **`amount_paid`** = `SUM(payment.amount for POSTED payments pointing at the opening balance)`
- **`outstanding_balance`** = `amount − amount_paid` while the opening balance is `POSTED`, and `0` once it is `VOIDED`. Overpayment is refused, so it never goes below zero.
- **`payment_status`**: `UNPAID` if nothing is paid, `PARTIAL` if some is paid and some is owed, `PAID` when nothing is owed, and `NOT_APPLICABLE` when `VOIDED`.
- **Not revenue.** An opening balance is not a sale, so it never enters `total`, revenue or any sale figure. The revenue was counted in the old Excel records. Money paid toward it is cash received (§7.4).

**Birds**
- **`returned_quantity(item)`** = `SUM(return_item.quantity for POSTED returns of that sale item)`
- **`returnable_quantity(item)`** = `item.quantity − returned_quantity(item)`
- **`return_status`**: `NONE` if nothing returned; `FULL` if every item has `returnable_quantity == 0`; otherwise `PARTIAL`.

**Bulk versions** (`sales/selectors.py`, §1.3.2). `sale_figures(sale_ids)` gives every figure above for every sale asked for (`SaleFigures`), in five queries; `opening_balance_figures(ids)` gives `amount_paid`, `outstanding_balance` and `payment_status` of opening balances (`OpeningBalanceFigures`), in two; `returned_quantity_many` and `returnable_quantity_many` answer for sale items (every id gets an answer: 0 where the single version gives 0). For `crm`, `customer_sales_totals(customer_id)` and `customer_sales_totals_many(customer_ids)` give the four sums of §4.2 (`CustomerSalesTotals`: `total_purchases`, `total_paid`, `opening_owed`, `opening_paid`) over the customer's `CONFIRMED` sales and `POSTED` opening balances; the bulk one adds up `sale_figures` and `opening_balance_figures`, so a customer's totals can never disagree with the figures of that customer's sales. `sales` does not know which customers exist, so it answers every id (zeros when there is nothing). The single-record functions stay the definition, and tests check that each bulk function agrees with them.

**Money and birds are independent.** A return changes no money figure, and a refund changes no stock figure. A manager decides separately whether a return earns a refund, and a refund can be given with no return (for example, birds that died on the way never come back). A return can also be matched by an adjustment, which lowers what the customer owes. The adjustment can be linked to the return so the reason is traceable (§6.1), but nothing happens automatically.

Revenue is recognized at `total` regardless of cash actually received — `total` (revenue) and `amount_paid` (cash received) are always reported as two distinct figures, never conflated (see `finance` §7.4). Refunds and adjustments reduce revenue in the period they are made (§7.4).

### 6.3 Services (`sales/services.py`)

**`acquire_sale_lock(sale_id)`** and **`acquire_opening_balance_lock(opening_balance_id)`**
- **Permission:** none. Internal. Called by the money services of `finance` (`record_customer_payment`, `record_refund`, `void_payment`, `record_opening_balance_payment`), after the period lock (where they take one; voids do not) and before any account lock (§2.1, principle 7). `finance` imports them inside its functions, because a top-level import would be circular (`sales` calls `finance.acquire_period_lock`).
- Each locks one row (`select_for_update`) until the caller's transaction ends and returns its main fields as a shape (`SaleInfo`, `OpeningBalanceInfo`), never the model. An id that does not exist is a `NotFound` error. Refuses to run outside a transaction. This is how a payment, a refund or a void is kept from racing another change to the same sale or opening balance.

**`create_draft_sale(customer_id, user, channel="DIRECT", request_key=None)`**
- **Permission:** `sales.add_sale`
- Initiates a `Sale` shell in `DRAFT` status, no items yet, `discount = 0`, no `date` yet. The customer must exist and `channel` is `DIRECT` or `ONLINE` (default `DIRECT`). The system makes the `sale_number` from the sale's own id, in the same transaction (for example `S-000042`).
- Atomic + audited.

**`update_draft_sale(sale_id, changes, user)`**
- **Permission:** `sales.change_sale`
- `changes` is a `DraftSaleChanges` (§1.3.3). Changes `customer_id`, `channel` or `discount` on a draft.
- **Preconditions:** the sale is `DRAFT`; the customer exists; `0 <= discount <= subtotal`; `changes` changes at least one value (a key that is left out is not changed, and an update that changes nothing is refused, as in the other update services).
- **(Atomic & Locked)** Locks the `Sale` row → checks the preconditions → updates the fields → logs to `audit` with the diff, built by `audit.services.field_changes` (§8.2).

**`add_sale_item(sale_id, product_id, batch_id, qty, unit_price, user)`**
- **Permission:** `sales.change_sale`
- Preconditions: sale is `DRAFT`; the product is active; the batch is `ACTIVE`; `batch.product_id == product_id`; `1 <= qty <= 1,000,000`; `unit_price >= 0` with at most 2 decimal places; **the stock is enough**: this sale's items for the batch, this one included, ask for no more than the batch's `available_quantity` (§5.2). A draft does not reserve birds, so another draft can ask for the same birds, and `confirm_sale` checks again under the batch lock. Refusals: `product_not_active`, `batch_not_active`, `batch_product_mismatch` (a `ValidationFailed` on `batch_id`), `insufficient_stock`.
- Locks the `Sale` row first, so it cannot run at the same time as `confirm_sale`. No line total is stored: it is always worked out from `quantity × unit_price` (§6.1).
- Atomic + audited. Returns the new `SaleItem`.

**`update_sale_item(sale_id, item_id, changes, user)`**
- **Permission:** `sales.change_sale`
- `changes` is a `SaleItemChanges` (§1.3.3). Changes the `quantity` or `unit_price` of one line of a draft. To sell another product or batch, remove the line and add a new one. A key that is left out is not changed.
- **Preconditions:** the sale is `DRAFT`; the item belongs to this sale; `changes` changes at least one value (an update that changes nothing is refused); `1 <= quantity <= 1,000,000`; `unit_price >= 0` with at most 2 decimal places; the sale's `discount` is still not more than the subtotal after the change (`discount_would_exceed_subtotal`). When the quantity changes, up or down, the stock check of `add_sale_item` applies to the new quantity, so after any quantity change the line fits the stock as it is now. If the stock has dropped, the quantity must be lowered to what is available, or the line removed (removing is never refused for stock). A change of `unit_price` alone is not checked for stock.
- **(Atomic & Locked)** Locks the `Sale` row → checks the preconditions → updates the line → logs to `audit` with the diff, built by `audit.services.field_changes` (§8.2). Returns the `SaleItem`.

**`remove_sale_item(sale_id, item_id, user)`**
- **Permission:** `sales.change_sale`
- **Preconditions:** the sale is `DRAFT`; the item belongs to this sale; the sale's `discount` is still not more than the subtotal without this item (`discount_would_exceed_subtotal`).
- **(Atomic & Locked)** Locks the `Sale` row → logs to `audit` (action `DELETE`, with the product, batch, quantity and unit price of the line, written before the row goes) → deletes the item (the only hard delete in the system, allowed because a draft has not touched stock or money). Returns the draft `Sale`, so a screen can read its new figures through selectors.

**`confirm_sale(sale_id, user, date=None)`**
- **Permission:** `sales.confirm_sale`
- **(Atomic Transaction & Locked)**
  1. Takes the period lock in shared mode and reads the lock date (§7.3). Then locks the `Sale` row and checks it is `DRAFT`, has at least one item, its customer exists, `discount <= subtotal`, and `total > 0` (a sale with no value is not allowed; stock that leaves for free is recorded with `adjust_stock` and a note). Checks `date` (default today) against §2.4.2. Stock is checked as it is now, not as it was on that date. **Known limit in V1:** a sale dated up to 30 days back can make the stock of an earlier day look negative when the stock is replayed day by day. Only today's stock is protected. A day-by-day check is a possible later step.
  2. Calls `farm.services.acquire_batch_lock()` for every batch referenced by the sale's items (ascending batch id).
  3. Verifies that every item's product is active, its batch is `ACTIVE`, and the batch belongs to the product. Then verifies that, for each batch, the **total** quantity requested across all of the sale's items for that batch is `<= batch.available_quantity`. (Checking item by item is not enough: two items of 60 on the same batch would each pass against 100 available.)
  4. Sets `status = CONFIRMED`, `date` = the checked date and `confirmed_at` = now.
  5. Calls `farm.services.post_bird_movement()` for each line item (`type=SALE`, `quantity=-item.quantity`, `reference_id` tied to that `SaleItem`, `date` = the sale `date`) — `sales` never writes a `BirdMovement` row itself.
  6. Logs to `audit`.
- **Refusals:** `not_a_draft`, `no_items`, `discount_would_exceed_subtotal`, `sale_has_no_value` (all `Conflict`); from the date rules of §2.4.2 `date_in_future`, `date_too_old`, `date_too_early` and `period_locked` (`ValidationFailed` on `date`); then `product_not_active`, `batch_not_active`, `batch_product_mismatch` and `insufficient_stock`.
- This is the canonical example of a multi-app atomic operation: the lock, the validation, the status change, every per-item movement call, and the audit entry are all one transaction — a failure anywhere rolls back the whole confirmation, including any movements already posted for earlier items in the loop.

**`cancel_sale(sale_id, reason, user)`**
- **Permission:** `sales.cancel_sale`. The stock movements it posts are internal and need no further permission.
- **What cancel means:** the sale never really happened and the birds never left. Once birds have left, use a return (`record_return`) and/or a refund (`finance.record_refund`) instead.
- **Rules:**
  - `reason` is required.
  - A `DRAFT` sale can always be cancelled (nothing has moved).
  - A `CONFIRMED` sale can be cancelled only if `net_paid == 0`, it has no `POSTED` returns, and it has no `POSTED` adjustments. If money was paid, refund it first. A sale that was paid and then fully refunded has `net_paid == 0`, so it can be cancelled. If any birds have come back, it cannot be cancelled (unless that return is voided first). If an adjustment was recorded, void it first.
  - A `CANCELLED` sale cannot be cancelled again.
- **(Atomic & Locked)**
  1. Locks the `Sale` row and checks the rules above.
  2. If the sale was `CONFIRMED`: acquires the batch locks (ascending batch id) and posts a positive `SALE_REVERSAL` movement per item through `farm.services.post_bird_movement()` (`reference_id` = the `SaleItem`, `date` = today). The original `SALE` movements are never edited.
  3. Sets `status = CANCELLED`, `cancelled_at` = now, `cancelled_by` and `cancel_reason`.
  4. Logs to `audit` (action `CANCEL`).
- **Refusals:** `already_cancelled`, `sale_has_payments`, `sale_has_returns` and `sale_has_adjustments` (all `Conflict`), and `ValidationFailed` on `reason`; `NotFound` for the sale. A draft is never refused for money, returns or adjustments. It takes no typed date, so it takes no period lock. Lock order: the `Sale` row, then the batches in ascending id.
- **Dated like a void.** The sale keeps counting in revenue for the period it was confirmed, and the cancellation takes its value out in the period it happened (§7.4). A locked period never changes.

**`record_return(sale_id, items, date, reason, user, notes=None, request_key=None)`**
- **Permission:** `sales.record_return`
- **Input:** `items` is a list of `ReturnLine` values (sale item id and quantity, §1.3.3). `reason` is required. `request_key` is described in §2.4.6.
- **Preconditions:** the sale is `CONFIRMED`; `items` is not empty; **no `sale_item_id` appears twice** in the list (two lines for the same item could each pass alone and together return more than was sold); every `sale_item_id` belongs to this sale; each `1 <= qty <= returnable_quantity(item)`; `date` follows §2.4.2 and is not before the sale `date`.
- **(Atomic & Locked)**
  1. Locks the `Sale` row and validates the input.
  2. Acquires the batch locks for the affected batches (ascending batch id).
  3. Creates the `SaleReturn` and one `SaleReturnItem` per line.
  4. For each line: calls `farm.services.post_bird_movement()` (the sale item's batch, `+qty`, `type=RETURN`, `reference_id` = the `SaleReturnItem`, `date` = the return date), then `farm.services.start_quarantine()` for the same batch and quantity (`date` = the return date, reason "Returned: sale <sale_number>", `reference_id` = the `SaleReturnItem`).
  5. Logs to `audit`.
- **Why quarantine:** returned birds may be damaged or carry disease. They come back as live stock, but they are not sellable until a Farm Manager releases them, or they are recorded as died, using the normal quarantine services (`release_quarantine`, `record_mortality` from quarantine).
- Moves no money. Whether the customer gets a refund is a separate step (`finance.record_refund`).
- Birds that died on the way or at the customer's never come back, so there is no return for them. Their stock was already deducted at the sale, so only a refund (if agreed) is recorded.
- **Refusals:** `sale_not_confirmed` and `return_exceeds_sold` (both `Conflict`); `no_items` and `duplicate_item` (`ValidationFailed` on `items`); the date rules of §2.4.2 (`date_in_future`, `date_too_old`, `date_too_early`, all on `date`); `NotFound` for a sale, or a sale item that is not on this sale. No lock date applies.

**`void_return(return_id, reason, user)`**
- **Permission:** `sales.void_return`
- Voids a return that was recorded by mistake (for example a wrong quantity) and takes those birds out of stock again. To correct a return, void it and record the right one.
- **Preconditions:** the return is `POSTED`; `reason` is given; and **none of the returned birds has left quarantine yet**, meaning each return item's `START` event has no `RELEASE` or `DIED` events. If any bird has been released (it may already be sold) or has died, the void is refused and nothing is written. In that case the stock difference is corrected with `adjust_stock` and a note. The void is also refused while a `POSTED` sale adjustment is linked to the return. Void the adjustment first, so a reduction in what is owed is never left pointing at birds that were not returned.
- **(Atomic & Locked)**
  1. Locks the `Sale` row and checks the preconditions.
  2. Acquires the batch locks for the affected batches (ascending batch id).
  3. For each return item: calls `farm.services.void_quarantine()` for its `START` event, then `farm.services.post_bird_movement()` (`-qty`, `type=RETURN_REVERSAL`, `reference_id` = the `SaleReturnItem`, `date` = today).
  4. Marks the `SaleReturn` as `VOIDED` and fills `voided_by`, `voided_at`, `void_reason`.
  5. Logs to `audit` (action `VOID`).
- **Effect:** `live_quantity` and `quarantined_quantity` both drop by the returned quantity, so `available_quantity` does not change. `returnable_quantity` is restored. If nothing else blocks it, the sale can be cancelled again.
- **Refusals:** `already_voided`, `quarantine_touched` and `adjustment_linked` (all `Conflict`), and `ValidationFailed` on `reason`.

**`record_sale_adjustment(sale_id, amount, reason, notes, user, sale_return_id=None, request_key=None)`**
- **Permission:** `sales.record_adjustment`
- **Use:** lower what a customer owes, for returned birds, damage that is waived, a discount agreed afterwards, or another reason. It moves no money and no birds.
- **Preconditions:** the sale is `CONFIRMED`; `0 < amount <= sale.outstanding_balance` (an adjustment can never push the balance below zero; anything beyond what is owed must be refunded instead); `notes` is given; `reason` is one of the four values. If `sale_return_id` is given, that return must belong to this sale and be `POSTED`. If `reason` is `RETURNED_BIRDS`, `sale_return_id` is required.
- **(Atomic & Locked)**
  1. Locks the `Sale` row and checks the preconditions.
  2. Creates the `SaleAdjustment` (`date` = today, `status` = `POSTED`, linked to the return if one was given).
  3. Logs to `audit` (action `CREATE`).
- No `FinancialTransaction` is created and no stock moves.
- **Refusals:** `sale_not_confirmed`, `return_voided` and `adjustment_exceeds_balance` (all `Conflict`); `return_required` (`ValidationFailed` on `sale_return_id`); `invalid_choice` on `reason`; `required` or `too_short` on `notes`; `NotFound` for a sale, or for a return that is not on this sale. No lock date applies, because the date is always today. Lock order: the `Sale` row.
- **Effect:** `outstanding_balance` goes down by `amount`. Revenue goes down by `amount` in the period of the adjustment (§7.4).

**`void_sale_adjustment(adjustment_id, reason, user)`**
- **Permission:** `sales.void_adjustment`
- **Use:** an adjustment was recorded by mistake (wrong amount, wrong sale or wrong link). To correct it, void it and record the right one.
- **Preconditions:** the adjustment is `POSTED`; `reason` is given; its sale is `CONFIRMED`.
- **(Atomic & Locked)**
  1. Locks the `Sale` row and checks the preconditions.
  2. Marks the adjustment `VOIDED` and fills `voided_by`, `voided_at`, `void_reason`.
  3. Logs to `audit` (action `VOID`).
- **Refusals:** `already_voided` and `sale_not_confirmed` (both `Conflict`), and `ValidationFailed` on `reason`.
- **Effect:** `outstanding_balance` goes back up. In reports the adjustment stays in its own period and the void counts in the period of the void (§7.4).

**`record_opening_balance(customer_id, amount, notes, user, request_key=None)`**
- **Permission:** `sales.record_opening_balance`
- **Use:** the one-time move from Excel (§11). Records what a customer already owed. It moves no money and no birds.
- **Preconditions:** the customer exists; `0 < amount` within the money limit (§2.4.1); `notes` is given; the customer has no `POSTED` opening balance (the database rule of §2.4.5 stops two requests at once).
- **(Atomic)** Creates the `CustomerOpeningBalance` (`date` = today, `status` = `POSTED`) → logs to `audit` (action `CREATE`).
- No `FinancialTransaction` is created, no stock moves, and no sale exists.
- **Effect:** the customer's `outstanding_balance` goes up by `amount` (§4.2). Revenue does not change.
- **Refusals:** `opening_balance_exists` (`Conflict`); `NotFound` for a missing customer; and `ValidationFailed` on `amount` (above 0, two decimal places at most) or `notes` (3 to 500 characters). If two requests race, the database rule stops the second and it is refused with `opening_balance_exists` too. The same `request_key` returns the record that already exists (§2.4.6).

**`void_opening_balance(opening_balance_id, reason, user)`**
- **Permission:** `sales.void_opening_balance`
- **Use:** an opening balance was recorded by mistake (wrong customer or amount). To correct it, void it and record the right one.
- **Preconditions:** it is `POSTED`; `reason` is given; **no `POSTED` payment points at it** (void those payments first with `void_payment`, so money is never left pointing at a debt that no longer exists).
- **(Atomic & Locked)**
  1. Locks the opening balance row and checks the preconditions.
  2. Marks it `VOIDED` and fills `voided_by`, `voided_at`, `void_reason`.
  3. Logs to `audit` (action `VOID`).
- **Effect:** the customer's `outstanding_balance` goes back down. The row stays in history, and no money moves.
- **Refusals:** `already_voided` and `opening_balance_has_payments` (both `Conflict`); `NotFound`; and `ValidationFailed` on `reason` (3 to 500 characters). It takes no typed date, so it takes no period lock: the row lock is enough, because every payment toward it locks the same row first.

---

## 7. `finance` App

*Accounts, cash flows, expense categorization, and ledger tracking.*

### 7.1 Data Models

**`FinancialAccount`**

| Field | Type | Notes |
|---|---|---|
| name | CharField | required, not blank, 120 characters at most, unique (ignoring case) |
| type | Choices | `CASH`, `BANK`, `POS` |
| opening_balance | DecimalField | default `0`, `>= 0`. The balance at the start of `opening_date`. Can change only while the account has no transactions (`update_financial_account`) |
| opening_date | DateField | default today, not after today. No transaction can be dated before it. Changes only while the account has no transactions |
| is_active | BooleanField | default true |
| created_at | DateTimeField | auto |

**`FinancialTransaction`** *(the append-only cash-movement ledger — every account-affecting event, regardless of cause, is one row here)*

| Field | Type | Notes |
|---|---|---|
| account | ForeignKey → `FinancialAccount` | required, `PROTECT` |
| direction | Choices | `IN`, `OUT` |
| amount | DecimalField | `> 0` |
| date | DateField | when the money moved. Given by the user (default today) under §2.4.2; always today for a `REVERSAL` |
| type | Choices | `CUSTOMER_PAYMENT`, `CUSTOMER_REFUND`, `EXPENSE`, `TRANSFER`, `REVERSAL` |
| reverses | OneToOneField → `FinancialTransaction` (itself) | nullable. Set only on a `REVERSAL`: points to the original transaction it cancels. An original can be reversed only once |
| reference | CharField | — |
| description | TextField | — |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto. The moment the row was written; `date` stays the business date |

Direction and type always go together: `CUSTOMER_PAYMENT` is `IN`; `CUSTOMER_REFUND` and `EXPENSE` are `OUT`; a `TRANSFER` is one `OUT` and one `IN`; a `REVERSAL` has the opposite direction of the transaction it cancels.

**`Payment`** *(one table for money received from a customer and money paid back to a customer; `type` says which)*

| Field | Type | Notes |
|---|---|---|
| sale | ForeignKey → `sales.Sale` | nullable, `related_name="payments"`. Empty when the payment is on an opening balance |
| opening_balance | ForeignKey → `sales.CustomerOpeningBalance` | nullable, `related_name="payments"`. Set only when the payment is on an opening balance |
| type | Choices | `PAYMENT`, `REFUND` |
| financial_transaction | OneToOneField → `FinancialTransaction` | required — the one transaction this row represents: `IN` for a `PAYMENT`, `OUT` for a `REFUND` |
| amount | DecimalField | always `> 0`, for both types. A refund is a `REFUND` row with a positive amount, never a negative number |
| method | Choices | `CASH`, `BANK`, `POS`. Must equal the `type` of the account used |
| notes | TextField | for a refund, record the reason |
| received_by | ForeignKey → `users.User` | required, `PROTECT`. The user who recorded it (for a refund, the user who paid it out) |
| created_at | DateTimeField | auto |
| request_key | UUIDField | nullable, unique (§2.4.6) |
| status | Choices | `POSTED`, `VOIDED`; default `POSTED` |
| voided_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when voided |
| voided_at | DateTimeField | nullable; set when voided |
| void_reason | TextField | nullable; required when voided |

A payment points at **exactly one** of a sale or an opening balance, never both and never neither (a database rule, §2.4.5). A payment on an opening balance is always of type `PAYMENT`: V1 has no refund on an opening balance (§9.2).

A `REVERSAL` transaction is the mirror image of the one it cancels: same account, same amount, opposite direction, and `reverses` points at the original. Its date is the day the void is done. The system sets it; it is never typed in. So the original stays in its own period and the correction lands in the current one. The original transaction is never edited or deleted, so the ledger shows both. Reversals are created only by `void_payment`, `void_expense` and `void_transfer`. The reversing transaction of a voided row is found through `reverses`, so there is no separate field to keep in step.

**`PeriodLock`** *(append-only; the newest row holds the current lock date)*

| Field | Type | Notes |
|---|---|---|
| locked_until | DateField | required, before today |
| reason | TextField | required |
| created_by | ForeignKey → `users.User` | required, `PROTECT` |
| created_at | DateTimeField | auto |

**`Expense`**

| Field | Type | Notes |
|---|---|---|
| financial_transaction | OneToOneField → `FinancialTransaction` | required — the one `OUT` transaction this expense represents |
| category | Choices | `FEED`, `TRANSPORTATION`, `HEALTH`, `UTILITIES`, `CONSUMABLES`, `RENT`, `WAGES`, `OTHER` |
| batch | ForeignKey → `farm.Batch` | nullable |
| created_at | DateTimeField | auto |
| request_key | UUIDField | nullable, unique (§2.4.6) |
| notes | TextField | — |
| status | Choices | `POSTED`, `VOIDED`; default `POSTED` |
| voided_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when voided |
| voided_at | DateTimeField | nullable; set when voided |
| void_reason | TextField | nullable; required when voided |

**`Transfer`** *(a coordinating record binding the two `FinancialTransaction` legs of one internal movement)*

| Field | Type | Notes |
|---|---|---|
| source_transaction | OneToOneField → `FinancialTransaction` | `related_name="out_transfer"` |
| destination_transaction | OneToOneField → `FinancialTransaction` | `related_name="in_transfer"` |
| created_at | DateTimeField | auto |
| request_key | UUIDField | nullable, unique (§2.4.6) |
| notes | TextField | — |
| status | Choices | `POSTED`, `VOIDED`; default `POSTED` |
| voided_by | ForeignKey → `users.User` | nullable, `PROTECT`; set when voided |
| voided_at | DateTimeField | nullable; set when voided |
| void_reason | TextField | nullable; required when voided |

Transfers move money between the business's own accounts — they are never revenue or expense, and are explicitly excluded from revenue/expense reporting aggregations (§7.4).

### 7.2 Derived Properties (not stored)

- **`account_current_balance`** = `opening_balance + SUM(amount for transaction in account.transactions where direction == IN) − SUM(amount for transaction in account.transactions where direction == OUT)`. This counts every transaction, including voided ones and their `REVERSAL` rows, which cancel each other out.
- **Bulk versions** (`finance/selectors.py`, §1.3.2): `account_current_balance_many(account_ids)` (two queries), `sale_payment_totals_many(sale_ids)` (one query; money received and paid back as `SalePaymentTotals`, the two figures `sales` needs for every sale on a page) and `opening_balance_amount_paid_many(opening_balance_ids)` (one query).
- **No overdraft:** a new refund, expense or transfer is refused if it would take the balance below zero (§2.4.7). Only a void can cause a negative balance, and the integrity check reports it as a warning.

### 7.3 Services (`finance/services.py`)

**`acquire_period_lock()`**
- **Permission:** none. Internal. Called first, before any row lock, by the six services that take a typed money date (§2.4.2): `sales.confirm_sale` and, in `finance`, `record_customer_payment`, `record_opening_balance_payment`, `record_refund`, `record_expense` and `execute_transfer`. Voids do not take it.
- Takes the period lock in shared mode (a PostgreSQL advisory transaction lock) until the caller's transaction ends, then reads and returns the lock date, or `None` if no lock date is set. Any number of services can hold it together, but `set_lock_date` needs it alone, so an entry is either saved before the lock date moves or checked against the new one. The date is read after the lock is held, and that is the only safe order. Refuses to run outside a transaction. It is the only place in `finance` that uses raw SQL (the advisory lock), and it touches no table.

**`acquire_account_lock(account_ids)`**
- **Permission:** none. Internal, callable only from other services in `finance`.
- Locks the given account rows (`select_for_update`) in ascending account id, inside the caller's transaction, and returns the locked accounts by id. An id that does not exist is a `NotFound` error. Refuses to run outside a transaction. Used by `record_refund`, `record_expense` and `execute_transfer`, so the balance check and the write cannot be split by another request (§2.4.7).
- Also used by `record_customer_payment` and `record_opening_balance_payment` (after the `Sale` or opening balance row), so a payment cannot land on an account at the moment it is being deactivated or its opening balance is being changed, and by `update_financial_account` and `deactivate_financial_account`. Voids do not lock the account, because they are never blocked by it.

**`set_lock_date(locked_until, reason, user)`**
- **Permission:** `finance.set_lock_date`
- **Preconditions:** `locked_until` is a date before today (`lock_date_not_past`) and differs from the current lock date (`lock_date_unchanged`); `reason` is given. It can be moved back to reopen a period; every change is a new row, so the history stays.
- **(Atomic)** Takes the period lock exclusively → creates the `PeriodLock` row → logs to `audit` (entity `PERIOD_LOCK`).
- **No race with a backdated entry:** the six services of §2.4.2 take the same period lock in shared mode (a PostgreSQL advisory transaction lock) before any row lock, then read the lock date. So an entry is either saved before the lock moves or checked against the new date.

**`record_customer_payment(sale_id, amount, account_id, method, user, date=None, request_key=None)`**
- **Permission:** `finance.add_payment`
- **(Atomic)**
  1. Takes the period lock in shared mode and reads the lock date, then locks the `Sale` row and checks it is `CONFIRMED` (payments are only taken on confirmed sales).
  2. Locks the account (`acquire_account_lock`, after the `Sale` row), then validates `0 < amount <= sale.outstanding_balance` (V1 rejects overpayment — no customer credit/wallet concept yet), that the account exists and is active, and that `method` equals the account's type.
  3. Creates a `FinancialTransaction` (`direction=IN`, `type=CUSTOMER_PAYMENT`).
  4. Creates the child `Payment` row (`type=PAYMENT`) tied to that transaction.
  5. Logs to `audit`.
- **Refusals:** `sale_not_confirmed`, `account_not_active` and `overpayment` (all `Conflict`); `method_mismatch` (`ValidationFailed` on `method`); and the date rules of §2.4.2 (`date_in_future`, `date_too_old`, `date_too_early`, `period_locked`, all on `date`), where `date` (default today) is also not before the account's `opening_date` or the sale `date`. Lock order: the period lock, then the `Sale` row, then the account row (§2.1, principle 7). The same `request_key` returns the payment that already exists (§2.4.6).

**`record_opening_balance_payment(opening_balance_id, amount, account_id, method, user, date=None, request_key=None)`**
- **Permission:** `finance.add_payment`
- Takes a payment toward a customer's opening balance. It is a separate service from `record_customer_payment` because the target and the lock are different (§1.1).
- **(Atomic)**
  1. Locks the `CustomerOpeningBalance` row and checks it is `POSTED`.
  2. Locks the account (`acquire_account_lock`, after the opening balance row), then validates `0 < amount <= outstanding_balance` (no overpayment), that the account exists and is active, and that `method` equals the account's type.
  3. Creates a `FinancialTransaction` (`direction=IN`, `type=CUSTOMER_PAYMENT`).
  4. Creates the child `Payment` row (`type=PAYMENT`, `opening_balance` set, `sale` empty) tied to that transaction.
  5. Logs to `audit`.
- Touches no stock and no revenue figure.
- **Refusals:** `opening_balance_not_posted`, `account_not_active` and `overpayment` (all `Conflict`); `method_mismatch` (`ValidationFailed` on `method`); `NotFound` for a missing opening balance or account; and the date rules of §2.4.2 (`date_in_future`, `date_too_old`, `date_too_early`, `period_locked`, all on `date`), where `date` (default today) is also not before the account's `opening_date` or the opening balance's `date`. Lock order: the period lock, then the `CustomerOpeningBalance` row, then the account row (§2.1, principle 7). The same `request_key` returns the payment that already exists (§2.4.6).

**`record_refund(sale_id, amount, account_id, method, user, date=None, notes=None, request_key=None)`**
- **Permission:** `finance.record_refund`
- Full or partial: `amount` can be any amount up to what the customer has paid and has not yet been refunded. Several partial refunds are allowed until `net_paid` reaches 0.
- **(Atomic)**
  1. Takes the period lock in shared mode and reads the lock date, then locks the `Sale` row and checks it is `CONFIRMED`.
  2. Locks the account (`acquire_account_lock`, after the `Sale` row) and validates `0 < amount <= sale.net_paid`, that the account is active, that `method` equals the account's type, and that the account balance is at least `amount` (no overdraft, §2.4.7). `date` follows §2.4.2, and `amount` must also be no more than `net_paid` at the end of every day from `date` to today, so a refund is never dated before the money it gives back.
  3. Creates a `FinancialTransaction` (`direction=OUT`, `type=CUSTOMER_REFUND`).
  4. Creates the child `Payment` row (`type=REFUND`) tied to that transaction.
  5. Logs to `audit`.
- Does not touch stock, and is not linked to any return. The two are independent (§6.2).
- **Refusals:** `sale_not_confirmed`, `account_not_active`, `refund_exceeds_paid` and `overdraft` (all `Conflict`); `method_mismatch` (`ValidationFailed` on `method`); and the date rules of §2.4.2 (`date_in_future`, `date_too_old`, `date_too_early`, `period_locked`, all on `date`), where `date` (default today) is also not before the account's `opening_date` or the sale `date`. `refund_exceeds_paid` covers both a refund above `net_paid` today and one above `net_paid` on any day from `date` to today. `overdraft` is the daily balance check of §2.4.7. Lock order: the period lock, then the `Sale` row, then the account row (§2.1, principle 7). The same `request_key` returns the refund that already exists (§2.4.6).

**`void_payment(payment_id, reason, user)`**
- **Permission:** `finance.void_payment`
- Voids a payment or a refund that was recorded by mistake. One service covers both types. The original row is never deleted or edited, apart from its void marker. To correct an amount, void it and record the right one.
- **Preconditions:** the `Payment` is `POSTED`; its sale is `CONFIRMED` (for a payment on an opening balance, that opening balance is `POSTED` instead); `reason` is given. Voiding a `PAYMENT` on a sale has one more rule: `payment.amount <= sale.net_paid`, so a void can never leave more money refunded than received. (If the customer was already refunded, void the refund first.)
- **(Atomic)**
  1. Locks the `Sale` row (or the opening balance row, for a payment on one) and checks the preconditions.
  2. Creates a reversing `FinancialTransaction` on the same account: same amount, opposite direction, `type=REVERSAL`, `reverses` = the original transaction, dated today (the day of the void).
  3. Marks the `Payment` as `VOIDED` and fills `voided_by`, `voided_at`, `void_reason`.
  4. Logs to `audit` (action `VOID`).
- **Effect:** a voided payment stops counting toward `amount_paid`, so the outstanding balance goes back up. A voided refund stops counting toward `amount_refunded`, so `net_paid` goes back up. The account balance stays correct because the original and the reversal both remain in the ledger. Period reports count the original in its own period and the reversal in the period of the void (§7.4).
- A mistaken payment is **voided, not refunded**. A refund would also lower revenue (§7.4), which would be wrong because the sale itself was not refunded.
- **Refusals:** `already_voided`, `sale_not_confirmed`, `opening_balance_not_posted` (a payment on an opening balance whose balance is not `POSTED`; the services never produce that state, so it is a safety check) and `void_exceeds_net_paid` (all `Conflict`), and `ValidationFailed` on `reason` (3 to 500 characters). A void takes no typed date, so it takes no period lock and no account lock: it locks the `Sale` row first, and every payment and refund on that sale locks the same row first, so they cannot race with it. A void is never blocked by an account balance, and it works on an inactive account. A payment on an opening balance locks the opening balance row instead of the `Sale` row, and has no `void_exceeds_net_paid` rule, because an opening balance has no refunds.

**`record_expense(amount, account_id, category, user, date=None, batch_id=None, notes=None, request_key=None)`**
- **Permission:** `finance.add_expense`
- **Preconditions:** `0 < amount`, within the money limit (§2.4.1); `category` is one of the listed values; the account exists and is active; `batch_id`, if given, exists (a batch of any status, and the date need not be after its `start_date`, because late costs and chick purchases are real); `notes`, if given, is at most 2,000 characters.
- **(Atomic)** Takes the period lock in shared mode and reads the lock date → locks the account (`acquire_account_lock`) and checks that the account is active and that it holds at least `amount` at the end of every day from `date` to today (§2.4.7) → creates a `FinancialTransaction` (`direction=OUT`, `type=EXPENSE`, dated `date`, checked against §2.4.2) → creates the linked `Expense` detail row → logs to `audit`.
- **Refusals:** `account_not_active` and `overdraft` (both `Conflict`); `invalid_choice` on `category`; `NotFound` for a missing account or batch; `ValidationFailed` on `amount`; and the date rules of §2.4.2 (`date_in_future`, `date_too_old`, `date_too_early`, `period_locked`, all on `date`), where `date` (default today) is also not before the account's `opening_date`. Lock order: the period lock, then the account row (§2.1, principle 7). The same `request_key` returns the expense that already exists (§2.4.6).

**`execute_transfer(source_account_id, dest_account_id, amount, user, date=None, notes=None, request_key=None)`**
- **Permission:** `finance.execute_transfer`
- **Preconditions:** `0 < amount`; the source and destination are different accounts; both exist and are active; `notes`, if given, is at most 2,000 characters.
- **(Atomic)** Takes the period lock in shared mode and reads the lock date → locks both accounts (`acquire_account_lock`, ascending id) and checks that the source holds at least `amount` at the end of every day from `date` to today (§2.4.7) → creates an `OUT` transaction on the source account → creates an `IN` transaction on the destination account → binds both to a single `Transfer` row → logs to `audit`.
- Both legs and the `Transfer` record are created together; a failure on either leg rolls back the whole transfer. Both legs carry the same date and the notes.
- **Refusals:** `account_not_active` and `overdraft` (both `Conflict`); `same_account` (`ValidationFailed` on `dest_account_id`); `ValidationFailed` on `amount`; `NotFound` for a missing account; and the date rules of §2.4.2 (`date_in_future`, `date_too_old`, `date_too_early`, `period_locked`, all on `date`), where `date` (default today) is also not before the `opening_date` of either account. Lock order: the period lock, then both account rows in ascending id (§2.1, principle 7), so two opposite transfers at once cannot block each other. The same `request_key` returns the transfer that already exists (§2.4.6).

**`void_expense(expense_id, reason, user)`**
- **Permission:** `finance.void_expense`
- Voids an expense that was recorded by mistake (wrong amount, wrong account, or never actually paid). To correct an amount, void it and record the right one.
- **Preconditions:** the `Expense` is `POSTED`; `reason` is given.
- **(Atomic)**
  1. Locks the `Expense` row and checks the preconditions.
  2. Creates a reversing `FinancialTransaction` on the same account: `IN`, `type=REVERSAL`, `reverses` = the expense's transaction, dated today.
  3. Marks the `Expense` as `VOIDED` and fills `voided_by`, `voided_at`, `void_reason`.
  4. Logs to `audit` (action `VOID`).
- **Effect:** the account balance goes back up. In reports the expense stays in its own period and the reversal counts as a negative expense in the period of the void.
- **Refusals:** `already_voided` (`Conflict`); `NotFound`; and `ValidationFailed` on `reason` (3 to 500 characters). A void takes no typed date, so it takes no period lock and no account lock: it locks the `Expense` row, and it is never blocked by an account balance or a lock date. It works on an inactive account.

**`void_transfer(transfer_id, reason, user)`**
- **Permission:** `finance.void_transfer`
- Voids a transfer that was recorded by mistake. To correct it, void it and record the right one.
- **Preconditions:** the `Transfer` is `POSTED`; `reason` is given.
- **(Atomic)**
  1. Locks the `Transfer` row and checks the preconditions.
  2. Creates two reversing transactions, both `type=REVERSAL` and dated today: an `IN` on the source account (`reverses` = the source transaction) and an `OUT` on the destination account (`reverses` = the destination transaction).
  3. Marks the `Transfer` as `VOIDED` and fills `voided_by`, `voided_at`, `void_reason`.
  4. Logs to `audit` (action `VOID`).
- Both reversing legs are created together or not at all. Neither the transfer nor its reversals ever count as revenue or expense.
- A void is never blocked by the current balance (§2.4.7). It can take an account below zero, and the integrity check reports that as a warning.
- **Refusals:** `already_voided` (`Conflict`); `NotFound`; and `ValidationFailed` on `reason` (3 to 500 characters). A void takes no typed date, so it takes no period lock and no account lock: it locks the `Transfer` row, and it is never blocked by an account balance or a lock date. It works on inactive accounts.

**`create_financial_account(name, type, opening_balance, user, opening_date=None)`**
- **Permission:** `finance.add_financialaccount`
- Creates a `FinancialAccount` (`is_active=True`). `name` is given and not already used (ignoring case); `type` is one of the listed values; `opening_balance >= 0`; `opening_date` (default today) is not after today. `opening_date` has no backdate limit and no lock-date check, because no money has moved on the account yet. A name that is already used is refused (`account_name_taken`); the database rule of §2.4.5 stops two requests at once.
- Atomic + audited.

**`update_financial_account(account_id, changes, user)`**
- **Permission:** `finance.change_financialaccount`
- `changes` is an `AccountChanges` (§1.3.3). Changes `name`, `is_active`, `opening_balance` or `opening_date`. `type` never changes (a `type` key is refused with `unknown_field`). A key sent as `None` is refused (`required`): an account has nothing to clear.
- **Preconditions:** the account exists; `changes` changes at least one value (an update that changes nothing is refused with `nothing_to_change`, as in the other update services). `opening_balance` and `opening_date` can change only while the account has no transactions at all (`account_has_transactions`), so a wrong starting figure can be corrected before use and never afterwards. A new name must not be used by another account, ignoring case (`account_name_taken`); the account's own name may change case.
- **An inactive account holds nothing.** When the change includes `is_active` or `opening_balance` and the account ends up inactive, its balance after the change must be `0` (`account_balance_not_zero`). So switching `is_active` to false follows the rule of `deactivate_financial_account`, and an inactive account's opening balance cannot be set above `0`. Switching `is_active` back to true reactivates the account. Renaming an inactive account that still holds money is allowed, because that change does not touch the balance.
- **(Atomic & Locked)** Locks the account row (`acquire_account_lock`) before checking, so the figures checked are the ones replaced and no payment can slip in between.
- Atomic + audited. `changes` is used to build the audit diff, built by `audit.services.field_changes` (§8.2).
- **Known V1 limit:** changing the `opening_balance` of an account that has no transactions can change that account's balance on a day on or before the lock date, because the lock date protects transaction dates only (§2.4.2). This is accepted in V1: an account without transactions has no period figures to disturb.

**`deactivate_financial_account(account_id, user)`**
- **Permission:** `finance.change_financialaccount`
- Locks the account row (`acquire_account_lock`), then sets `is_active=False`. **Preconditions:** the account is active (`already_inactive`) and its balance is `0` (`account_balance_not_zero`), so no money is left in an account nobody can use. Accounts referenced by any transaction are never deleted.
- An inactive account cannot be used for a new payment, refund, expense or transfer. Voids on it still work, and a void can put money back into an inactive account. The account is then reactivated to use that money.
- Atomic + audited.

No app outside `finance` creates a `FinancialTransaction`. `Payment` rows (payments and refunds) live in `finance` and are created only by `record_customer_payment`, `record_opening_balance_payment` and `record_refund`, which views call directly. `sales` reads payment figures for its derived values (§6.2) but never writes them. `finance` owns every row that touches an account balance.

### 7.4 Revenue, Cash, and Profit — kept distinct in reporting
- **Revenue** ≠ **cash received**: revenue is recognized at `Sale.total` regardless of how much has actually been paid.
- **Profit** ≠ `cash received − cash spent`: profit derives from revenue and costs (expenses), not raw cash flow.
- **Late entries count on their `date`, not on the day they were typed.** So figures for a day can change until that day is locked (§2.4.2). A locked period never changes.
- **Voids never change a past period.** The original entry stays in the period it was made, and the reversing entry counts in the period of the void. Two kinds of figure follow different rules on purpose:
  - **Current-state figures** (a sale's `amount_paid`, `net_paid`, `outstanding_balance`, and a customer's balance) ignore voided rows straight away, because they describe the truth today.
  - **Period reports** count every entry on its own date, reversals included.
- **Period cash figures** never count `TRANSFER` transactions or their reversals, so moving money between accounts never inflates anything. A reversal is netted against what it cancels, which is found through `reverses`:
  - **`total_money_received`** = `SUM(CUSTOMER_PAYMENT) − SUM(reversals of a CUSTOMER_PAYMENT)`
  - **`total_refunded`** = `SUM(CUSTOMER_REFUND) − SUM(reversals of a CUSTOMER_REFUND)`
  - **`total_expenses`** = `SUM(EXPENSE) − SUM(reversals of an EXPENSE)`
  - **`total_money_spent`** = `total_expenses + total_refunded`

  Each entry counts in the period of its own date. Refunds are shown on their own line, so they are never mistaken for expenses. Reports should show the net figure, with the voided amount visible on request, so a same-month mistake does not look like noise.
- **Opening balances are not revenue.** Money paid toward one is a `CUSTOMER_PAYMENT`, so it is counted in `total_money_received` for the day it arrives, but it never enters `total_revenue` or `profit`, because the sale was counted in the old Excel records.
- **`total_adjusted`** (for a date range) = `SUM(amount of adjustments dated in the range) − SUM(amount of adjustments voided in the range)`. Each adjustment counts in the period it was made, and a void counts in the period of the void. Adjustments are not cash, so they never appear in the cash figures above.
- **`total_cancelled`** (for a date range) = `SUM(sale.total for sales that were confirmed and whose cancellation date is in the range)`. A cancelled sale keeps counting in revenue for the period it was confirmed, and takes its value out in the period of the cancellation, exactly like a void.
- **`total_revenue`** (for a date range) = `SUM(sale.total for sales confirmed with a sale date in the range) − total_cancelled(range) − total_refunded(range) − total_adjusted(range)`. A cancellation, a refund or an adjustment lowers revenue in the period it is made, and a voided refund or adjustment adds it back in the period of the void.
- **`profit`** = `total_revenue − total_expenses(range)`. Refunds already reduce revenue, so they are not counted again as expenses. A void is a correction, not a loss: it only undoes the entry it reverses. Adjustments also lower revenue, so they are not counted again as expenses.
- Returns affect no money figure.

A full accrual/general-ledger system is explicitly out of scope for V1 (§9.3) — these are the minimum distinctions needed to avoid materially misleading reporting, not a complete accounting system.

---

## 8. `audit` App

*System-wide, append-only compliance logging.*

### 8.1 Data Model

**`AuditLog`** *(append-only — updates and deletions are blocked, including bulk ones (§2.4.5))*

| Field | Type | Notes |
|---|---|---|
| user | ForeignKey → `users.User` | required, `PROTECT` |
| action | Choices | `CREATE`, `UPDATE`, `DELETE`, `CONFIRM`, `CANCEL`, `VOID`, `LOGIN`, `LOGOUT`. (`DELETE` is used only when a draft sale item is removed; `LOGIN` and `LOGOUT` only by `audit_user_session`) |
| entity_type | Choices | one fixed list of model names, for example `SALE`, `MORTALITY`, `BIRD_MOVEMENT`. A name outside the list is refused |
| entity_id | PositiveIntegerField | — |
| changed_values | JSONField, nullable | delta dict, e.g. `{"field": {"from": x, "to": y}}` |
| created_at | DateTimeField | auto. When the entry was written |

One database index, on (`entity_type`, `entity_id`), so the history of one record can be found quickly.

### 8.2 Services (`audit/services.py`)

**`log_event(user, action, entity, delta=None)`**
- **Permission:** none. Internal, called only by other services, never from views.
- The single entry point every other app's service calls, at the end of its own atomic block, for every auditable mutation.
- Does **not** open its own transaction — participates in whatever `transaction.atomic()` block its caller is already inside (see §2.2, the Atomic-Audit Rule, which this function makes true by construction).
- Never called directly from a view — only from other apps' services.
- **What `audit.services` offers to other apps** (one public door, §1.2): `log_event`; `field_changes(before, after)`, which builds the `{"field": {"from": x, "to": y}}` entry of an update from the old and new values (money as text, dates as ISO dates), listing only fields that differ; and the action names (`CREATE`, `UPDATE`, `DELETE`, `CONFIRM`, `CANCEL`, `VOID`, `LOGIN`, `LOGOUT`). Other apps import these from `audit.services` and never from `audit.models` or `audit.changes`.
- **Preconditions:** it is running inside a transaction; `user` is an active, signed-in user; `entity` has been saved (it has an id); `action` and `entity_type` are from the lists above; `delta` can be saved as JSON (money is written as text, dates as ISO dates). A failed precondition raises an error, so the business write rolls back with it.

### 8.3 Derived values
None.

---

## 9. Decisions & Non-Goals

### 9.1 Settled decisions
- **Cancel vs return vs refund.** Cancel means the birds never left; it is blocked if `net_paid > 0` or any birds were returned (§6.3). Birds that have left are handled by `record_return` and/or `record_refund`.
- **Refunds** are `Payment` rows of type `REFUND` with positive amounts. They can be full or partial, up to `net_paid`. Refunds reduce revenue in the period they are paid.
- **Returns** are their own records (`SaleReturn`), not sale statuses. The sale shows derived labels (`refund_status`, `return_status`). Returned birds go back to their original batch and straight into quarantine.
- **Quarantine** is an event ledger (`START`, `RELEASE`, `DIED`, `VOID`), so partial releases and deaths in quarantine need no special handling.
- **Mortality limit** is the available stock (or the chosen quarantine incident), not live stock.
- **Batch status** gates selling: only an `ACTIVE` batch can be sold from. `COMPLETED` and `CANCELLED` are final, and the allowed changes are in §2.4.3. Mortality, quarantine, returns and adjustments work on any status, once the batch has started.
- **Confirming and cancelling sales** is manager-only (Sales Manager, Admin). Granting `sales.confirm_sale` to Sales Staff later is a one-line role change.
- **Services that make the roles usable** are part of V1: `create_product`, `update_product`, `change_batch_status`, `adjust_stock`, `create_financial_account`, `update_financial_account`, `deactivate_financial_account`, `update_draft_sale`, `update_sale_item`, `remove_sale_item`, `void_mortality`.
- **Payments and refunds are only recorded on `CONFIRMED` sales.**
- **Three movement types were added** (`SALE_REVERSAL`, `RETURN`, `RETURN_REVERSAL`) so `reference_id` always has one clear meaning (§5.1).
- **Voids.** `void_payment` (payments and refunds), `void_expense`, `void_transfer`, `void_return`, `void_mortality`, `void_sale_adjustment` and `void_opening_balance`. A voided row stays in history, marked `VOIDED` with who, when and why. A money void also adds reversing entries dated on the day of the void and linked to the original through `reverses`, so a locked period is never changed. Voiding needs more authority than recording: Admin and Accountant for money, Admin and Sales Manager for returns, Admin and Farm Manager for mortality.
- **A mistaken payment is voided, not refunded**, because a refund would wrongly reduce revenue.
- **Sale adjustments** (`SaleAdjustment`) lower what a customer owes with no money moving: returned birds, damage that is waived, or a discount agreed afterwards. They are separate from returns and from refunds. The link to a return exists for traceability and is required when the reason is `RETURNED_BIRDS`. An adjustment can't exceed the outstanding balance, is recorded and voided by Sales Manager and Admin, and a return can't be voided while a `POSTED` adjustment is linked to it. A sale with a `POSTED` adjustment can't be cancelled.
- **Only an Admin invites users** (`create_user`): there is no public sign-up. No one but the user ever knows their password: the Admin enters an email, the person gets a one-time link to a welcome page and chooses their own password, which also verifies the email. Usernames are lower case and unique ignoring case. Typos are fixed with `update_user` while the invite is pending, and a pending user can be given no role until they have set a password.
- **A user can hold several roles** and gets the combined permissions of all of them. Roles are added or removed one at a time by an Admin (`assign_user_permissions`). The last Admin can never lose the role or be deactivated. Combining roles can remove a safeguard (for example Sales Staff plus Accountant can record and void a payment), and that is the Admin's choice.
- **Customers' unpaid Excel balances come in as opening balances.** `CustomerOpeningBalance` (in `sales`) is one amount per customer: no sale, no birds, never revenue. Payments toward it use the normal `Payment` and `FinancialTransaction` path through `record_opening_balance_payment`, and a customer's outstanding balance is what they owe on sales plus what they owe on the opening balance (§4.2). It is recorded and voided by Admin and Sales Manager, and can be voided only while nothing has been paid against it. A legacy-sale flag was rejected because it would put an exception into every stock rule and into the integrity check.
- **Validation and guardrails (§2.4) are part of V1.** Money and sales can be dated up to 30 days back, so late entries carry the right date; an Admin's lock date stops a checked period from changing; farm events can be backdated up to 7 days. Cancelling a sale is dated like a void. New refunds, expenses and transfers cannot take an account below zero (voids are exempt). Every create service accepts a `request_key` so a double click cannot post twice. Customers' phone and email are unique when given.
- **Ledgers cannot be changed or deleted**, in code, in bulk or in Django admin. `check_integrity` tests the facts in §2.4.4 after every deploy and every night.
- **The API comes after the V1 demo and is an adapter.** The demo screens are plain Django. The API uses DRF, but only in adapter files, so services never depend on it (§1.3.6). Clients sign in with stored tokens that can be revoked at once: browsers through the Next.js server, which keeps the tokens in httpOnly cookies, and mobile apps through secure storage (§1.3.7). Typed errors, selectors, service return values and the shared view-permission helper are built from the first line of service code, because the demo needs them too (§1.3.1 to §1.3.4).

- **Data shapes are named and each check has one home.** Services and selectors have type hints and no unnamed dictionaries (§1.3.3). Forms and serializers check shape, services check permission, limits and business rules, and the database is the safety net (§2.4).

### 9.2 Still open
- **A return cannot be voided once any of its birds has been released or has died.** The stock difference is then corrected with `adjust_stock`, but the return record keeps its original quantity. This is a deliberate limit: those birds may already be sold, so reversing them automatically could be wrong.

- **An old debt cannot be partly forgiven in V1.** An opening balance has no refund, return or adjustment (§6.1). If a customer is excused part of an old debt, either leave it open, or void and re-record a lower amount while nothing has been paid against it. An adjustment for opening balances is planned (§9.4).

### 9.3 Explicit non-goals for V1
Not building yet, though the architecture must not preclude them later: health records/treatments beyond mortality and quarantine; full accrual accounting/general ledger; taxes; payroll; delivery management; customer wallets/credit; overpayment handling; formal credit notes (the `SaleAdjustment` covers the V1 need); multi-company tenancy; microservices; complex event streaming; AI analytics; chat channels and an AI agent (both planned, §9.4).

**Forward-compatibility already designed in:**
- `Sale.channel` includes `ONLINE` from day one — a future storefront creates the same `Customer`/`Sale`/`SaleItem`/`Payment`/`BirdMovement`/`FinancialTransaction` records through the same services, not a parallel data model.
- `Customer.user_account` is a nullable, unique link to `users.User`, unused in V1. A future storefront signup links to an *existing* customer wherever identity can be established, rather than duplicating them. The linking service and its rules come with the storefront (§9.4).
- Inventory reservation (cart → checkout → reservation → payment → confirmed sale) is a new state to add to the `farm`/`sales` service flow later, not a new inventory model.


### 9.4 Planned for the next versions
These are wanted but not built in V1. Each one adds columns, tables or apps, and changes nothing that already exists.
- **Selling by weight as well as by bird.** The sale line gets a pricing basis (per bird or per kg) and, for per-kg lines, a weight. The line's value changes in the one place it is defined (§6.1). Stock still counts birds only.
- **Preset prices.** A price list per product and pricing basis pre-fills `unit_price` when a line is added. The price actually used stays on the line, so past sales never change when the list does.
- **Feed.** Its own ledger in kilograms or bags: purchases in, daily use out per batch. A purchase creates an `Expense` and a feed movement in one transaction. Feed items are separate from `Product`.
- **Health.** Vaccination and treatment records on a batch, including a medication-withdrawal hold. The hold subtracts inside the one definition of `available_quantity` (§5.2), so no sale can get around it.
- **Weigh-ins and feed conversion.** Weight samples per batch, then the feed conversion ratio from the feed used and the weight gained.
- **Storefront account linking.** `link_user_account` and the self-service sign-up rule come with the storefront. `Customer.user_account` already exists for it (§4.1).
- **Adjustments on opening balances.** Forgiving part of an old debt after payments have started, with the same traceability as a sale adjustment (§6.1).
- **Batch suggestion for a sale.** When a customer asks for more birds than one batch holds, the sale needs one line per batch (§6.1, §6.3), and the system never splits an order by itself. A helper, in the screen or agent layer, can suggest the split (for example the oldest batch first) and then call `add_sale_item` once per batch. It only suggests: the salesperson, or the user who confirms the agent's proposal, decides which batches to use, because age, weight and price differ. It adds no write path and no rule to the services.
- **Chat channels (Telegram, then WhatsApp).** A chat bot is one more thin adapter beside the web views and the API (§1.1, §1.3): it calls the same services as a real `users.User`, so permissions, audit and the typed errors apply unchanged and no business rule lives in the bot. Rules for when it is built:
  - A table links a Telegram ID or phone number to a `User`; only an Admin can create or revoke a link, and unlinked senders are refused.
  - The `request_key` is a UUID (§5.1), so it is made from the channel and the platform's message id (a fixed, repeatable conversion), never the raw id. A redelivered webhook then makes the same key and records nothing twice.
  - Every write replies with a summary and needs a Confirm step; money actions and voids always do.
  - A small fixed command set only: read-only queries first (stock, who owes, today's sales), then a few writes (mortality, payment). Free text is never turned directly into a write; the later agent below may only propose one.
  - The audit row records the channel (`web`, `api`, `telegram`, `whatsapp`) in a new nullable `AuditLog` column. This is separate from `Sale.channel`, which says how the customer ordered, not how staff entered it.
  - The identity link table and the agent's `pending_action` table live in a new `channels` app. It calls services like any other adapter and writes only its own tables.
  - Incoming webhooks are verified as coming from the platform and rate-limited per user.
  - Order: Telegram for staff first (read-only, then writes), WhatsApp later for customers, together with storefront account linking. WhatsApp is charged per message and sends outside the 24-hour window need approved templates, so check current pricing and Meta's terms before building it.
- **Agent (conversation, voice, photos).** A later layer on top of the chat channels: an AI model that holds a conversation, reads freely, and *proposes* writes. It is another adapter over the same services (§1.1, §1.3), never a second write path. Rules for when it is built:
  - **Propose, then confirm.** The model can only create a `pending_action` (owner, service name, arguments, status, expiry). A button tap by the same user then calls the service directly, with the `pending_action` id as the `request_key`. The model is not involved in the confirm step. Rows are single-use; an edit creates a new proposal and cancels the old one.
  - **Confirmation text is written by code** from the stored arguments, never by the model, so what the user reads is exactly what will run.
  - **Reads are free, writes are never direct.** The agent's read tools use selectors; it has no tool that writes without a proposal.
  - **Checks at tap time:** the tapper's chat identity equals the proposal's owner, the status is `pending`, and the row has not expired. Webhook deliveries are de-duplicated by message or update id.
  - **Photos are evidence, not truth.** A count from a photo is an estimate; the agent states its uncertainty and the user confirms or corrects the number. Where possible it is checked against what is expected (batch quantity, purchase).
  - **Voice goes through a visible transcript**, and the proposal summary shows the actual numbers and names.
  - **Keep the originals** (photo or voice note, transcript, proposal, who confirmed) with the audit trail; records get an attachment link when this is built.
  - **Untrusted input:** customer names, notes, incoming messages and text inside images can carry instructions aimed at the model. The agent's power comes only from the confirming user's permissions and the confirm step.
  - **The database holds the truth**, not the conversation; the agent reads current figures each time.
  - **Limits:** per-user rate limits, a cap on tool calls per message, and a hard cap on amounts it can propose.
  - **Scope:** farm operations only, with a system prompt that refuses unrelated requests.
  - **Tests:** a fixed set of real messages, photos and voice notes with the expected proposals, re-run whenever the model or prompt changes.
  - **Terms and law, checked before building:** Telegram's Bot Developer Terms (privacy policy, data minimisation, encryption at rest, deletion on request, no building AI models from user data without explicit consent); for WhatsApp, the Business Solution Terms, including the Third Party Service Provider terms for using an AI vendor and the rule against using its data to build AI models; Nigerian data protection law.
  - **Order:** text on Telegram, then voice, then photos, then WhatsApp.
- **Operations before go-live (not code).** Backups with a tested restore (check the restore window of the database plan); a scheduled `check_integrity` (§2.4.8); a staging database, because migrations run on deploy and posted ledger rows cannot be edited afterwards; an error tracker; automated tests and the type check on every push; real email sending for password resets; two-step login for Admin and Accountant; the first Admin created by a setup command, never by sign-up.

**How V1 keeps room for them:**
- The bird ledger counts birds only; weight never enters it (§5.1).
- Each derived figure is defined in one place (§2.1, principle 3).
- The price used is stored on the sale line (§6.1).
- Mortality has a cause category from day one (§5.1).
- Roles come from one setup step that can be run again (§3.4).
- Every service takes the acting user and raises typed errors, and every create service takes an optional `request_key` (§2.4.6), so a chat adapter can call them like any other (§1.3.1, §2.3).
- Expenses already link to a batch, and `FEED` is already an expense category (§7.1).

---

## 10. V1 Completion Test (acceptance scenario)

The system is correct when this sequence works end-to-end, across every app boundary defined above. Expected figures are in brackets.

1. Create a customer (`crm.create_customer`) and a product (`farm.create_product`).
2. Create a batch of 1,000 birds (`farm.create_batch`, status `ACTIVE`). A `+1,000` `PLACEMENT` movement is posted (the first placement). [live 1,000, available 1,000]
3. Quarantine 20 birds (`farm.quarantine_stock`). [live 1,000, quarantined 20, available 980]
4. Record a mortality of 5, not from quarantine (`farm.record_mortality`). [live 995, available 975]
5. Confirm a sale of 100 birds (`sales.confirm_sale`). [live 895, available 875, total ₦450,000]
6. Customer pays ₦200,000 (`finance.record_customer_payment`). [outstanding ₦250,000, `payment_status` PARTIAL, account +₦200,000]
7. Try to cancel the sale (`sales.cancel_sale`). **Refused**, because money has been paid.
8. Customer returns 10 birds (`sales.record_return`). [live 905, quarantined 30, available 875, `return_status` PARTIAL]
9. Release 6 of the returned birds (`farm.release_quarantine`). [quarantined 24, available 881]
10. The other 4 returned birds die in quarantine (`farm.record_mortality` from quarantine). [live 901, quarantined 20, available 881]
11. Refund ₦20,000 (`finance.record_refund`). [`amount_paid` 200,000, `amount_refunded` 20,000, `net_paid` 180,000, `effective_total` 430,000, outstanding ₦250,000, account balance +₦180,000, `refund_status` PARTIAL]
12. That refund was the wrong amount: void it (`finance.void_payment`). [`amount_refunded` 0, `net_paid` 200,000, `effective_total` 450,000, `refund_status` NONE, account balance +₦200,000. The ledger keeps the ₦20,000 out and adds a ₦20,000 reversal in, dated on the day of the void. A report for the period of the refund still shows the refund; the reversal shows in the period of the void.]
13. Record the correct refund of ₦15,000. [`net_paid` 185,000, `effective_total` 435,000, outstanding ₦250,000, account balance +₦185,000]
14. Try to refund ₦200,000. **Refused**, because it is more than `net_paid` (₦185,000).
15. Try to void the original ₦200,000 payment. **Refused**, because ₦15,000 has been refunded and `net_paid` (₦185,000) is less than the payment.
16. Try to void the return from step 8. **Refused**, because 6 of its birds were released and 4 died.
17. Record a second return of 5 birds. [live 906, quarantined 25, available 881] Then void it (`sales.void_return`). [live 901, quarantined 20, available 881, returned quantity back to 10]
18. Record an adjustment of ₦45,000 for the returned birds (10 birds at ₦4,500), linked to the return from step 8 (`sales.record_sale_adjustment`, reason `RETURNED_BIRDS`). [`amount_adjusted` 45,000, `effective_total` 390,000, `net_paid` 185,000, outstanding ₦205,000. No money moved: the account balance is still +₦185,000]
19. Try an adjustment of ₦250,000. **Refused**, because it is more than the outstanding balance (₦205,000).
20. Try an adjustment of ₦5,000 linked to the second return (the one voided in step 17). **Refused**, because that return is voided.
21. Void the adjustment from step 18 (`sales.void_sale_adjustment`). [outstanding back to ₦250,000, `effective_total` 435,000, `amount_adjusted` 0. The adjustment stays in history, marked `VOIDED`]
22. Record a ₦10,000 feed expense (`finance.record_expense`), then void it (`finance.void_expense`). [account balance back to +₦185,000. For the expense period: ₦10,000 expense and a ₦10,000 reversal, net ₦0]
23. Transfer ₦50,000 from the bank account to the cash account (`finance.execute_transfer`), then void it (`finance.void_transfer`). [both account balances are back to what they were before the transfer. Revenue and expense reports show nothing for the transfer or its reversals]
24. Try to set a discount larger than a draft sale's subtotal (`sales.update_draft_sale`). **Refused.** Try to confirm a sale whose total is ₦0. **Refused.**
25. Try a return that lists the same sale item twice (`sales.record_return`). **Refused**, even if each line alone would be allowed.
26. Create a second batch of 100 birds and quarantine 10 there. Try to record a mortality on the first batch from that quarantine incident. **Refused**, because the incident belongs to another batch.
27. Record a mortality of 50 on the first batch by mistake (`farm.record_mortality`). [live 851, available 831] Then void it (`farm.void_mortality`). [live 901, available 881. The record stays, marked `VOIDED`, and `mortality_rate` ignores it]
28. Try an expense of ₦500,000 (`finance.record_expense`). **Refused**, because the account holds only ₦185,000. Try a refund of ₦1,000 from the cash account (`finance.record_refund`). **Refused**, because that account holds ₦0, although the customer has paid far more than that. Try a transfer from an account to itself. **Refused.**
29. Confirm a second sale of 5 birds, then cancel it with a reason on the next day (`sales.cancel_sale`). [live 901, available 881. The sale shows no balance owed. In revenue reports the sale counts in the period of its confirmation, which does not change, and the cancellation counts, as a deduction of ₦22,500, in the period of the cancellation]
30. Send the same payment of ₦10,000 twice with the same `request_key` (`finance.record_customer_payment`). [only one payment exists, and only one audit entry]
31. Try to add a sale item from a batch that is not `ACTIVE` (`sales.add_sale_item`). **Refused.** Try to add more birds than the batch has available, in one line, or in two lines of the same batch that are too many together. **Refused.** Try to change a line's quantity to more than the available stock (`sales.update_sale_item`), even when the change lowers it. **Refused.** A price-only change is allowed.
32. Try to change or delete a posted ledger row, in code (including a bulk update) and in Django admin. **Refused.**
33. Create a second customer and record an opening balance of ₦120,000 for them (`sales.record_opening_balance`, notes "Excel balance"). [that customer's outstanding ₦120,000. No stock moved, no money moved, and the day's revenue is unchanged]
34. Try a second opening balance for the same customer. **Refused**, because they already have one. Try one of ₦0. **Refused.**
35. The customer pays ₦50,000 toward it (`finance.record_opening_balance_payment`). [outstanding ₦70,000, the account balance goes up by ₦50,000, the day's revenue is unchanged]
36. Try to pay ₦80,000 toward it. **Refused**, because it is more than the ₦70,000 owed. Try to void the opening balance. **Refused**, because a payment has been made against it.
37. Void that ₦50,000 payment (`finance.void_payment`), then void the opening balance (`sales.void_opening_balance`). [the account balance is back to what it was before step 35, and outstanding is ₦0. The opening balance stays in history, marked `VOIDED`. Revenue is unchanged]
38. Give one user two roles (Sales Staff and Farm Staff). They can do the actions of both and nothing else. Try to remove the `Admin` role from the last Admin, and to deactivate the last active Admin. **Refused.** As an Admin, invite a user with `create_user`: the account is active, has no roles and no usable password, one invite email is sent (after commit), and the audit entry holds no password or link. A username typed as `Newbie` is saved as `newbie`. A second user with the same email or username in other letter case, or with an invalid username, is **refused.** A user without `users.manage_users` cannot invite users. Giving a role to a user who has not set a password yet is **refused.** With the invite still pending, `update_user` can fix a typo in the username and email: the old link stops working, one new invite is sent to the new address, and a username or email that is already used (in any letter case) is **refused.** Changing only a name sends no email. The invited user chooses a password through the invite link (a weak password is **refused**); after that `update_user` can still change their names but **refuses** a new username or email, and they can be given a role and can work. `resend_invite` works only for a user with no password yet, and is **refused** for one who has set it.
39. Run `check_integrity`. [no problems reported]
40. Every successful step above has an `AuditLog` entry, written inside that operation's own transaction. Voids are logged with action `VOID`. A refused step writes nothing.
41. **Dates** (run before steps 39 and 40). Record an expense dated 3 days ago on an account opened before then: accepted, and it counts in that day's report. A date in the future, more than 30 days back, or before the account's `opening_date` is **refused**. A payment or refund dated before its sale is **refused**, as is a sale dated before its batch started. An expense dated before the money it spends arrived is **refused**, even though today's balance covers it. A Sales Manager cannot set the lock date (Admin and Accountant can). An Admin sets it to yesterday: an entry dated yesterday is **refused**, one dated today is accepted, a void still works and is dated today, and yesterday's revenue and expenses do not change.

At that point the system enforces real business invariants end-to-end — not just CRUD forms wired to a database.

**Where this test lives (step 25).** `ops/tests/test_acceptance.py` runs steps 1 to 41 in order through the services, checks every figure in brackets, checks each refused step for its error type and code and for writing nothing, and checks that each success wrote an audit entry. It adds a short block of extra refusals next to these steps (payments, refunds, returns and adjustments on a draft or cancelled sale, a batch that stopped being active, a return with a linked adjustment, a refund dated before the money arrived). The revenue and expense *reports* named in steps 12, 22, 23, 29, 33, 35, 37 and 41 do not exist as code yet, so the test checks the ledger entries behind them; add the report checks when the reports are built. Three more files in `ops/tests/` sit beside it: `test_permissions.py` (reads the §3.4.5 table from this document and checks every service for every role and every pair of roles), `test_formulas.py` (every derived figure in a `selectors.py` is listed with the test that pins its hand-worked numbers, and a new figure with no entry fails) and `test_random_sequence.py` (a seeded random run of valid and invalid operations; a short run is part of every test run, and `GSF_RANDOM_SEEDS` and `GSF_RANDOM_OPS` make it longer, with a failure printing the seed and step).

---

## 11. Recommended Build Order

Already in place before step 1 (the pre-build work): the custom `User` model and `AUTH_USER_MODEL`, set before the first migration (§3.1).

1. Shared guardrails (§2.4) and the typed error classes (§1.3.1) — money, quantity and text validators; business time zone; farm-date rule and `FARM_BACKDATE_DAYS`; money-date rule and `MONEY_BACKDATE_DAYS`; the read-only ledger and void-marker model bases; `request_key` handling; read-only Django admin; PostgreSQL for development and tests (§2.4.5)
2. `audit` — `AuditLog` and `log_event()`, the logging foundation (needed by every service after it, starting with `users`)
3. `users` — accounts/authentication, `authorize()`, custom permissions, the role groups with several roles per user, and `create_user` / `resend_invite` / `update_user` / `assign_user_permissions` / `deactivate_user` with their last-Admin rules, the invite email and welcome page (with `PASSWORD_RESET_TIMEOUT = 86400`), a read-only admin for the user model, the lower-case username constraint, and `audit_user_session` for sign-in and sign-out (§3.2, §3.4)
4. `crm` — `Customer` (unique phone and email)
5. `farm` — `Product`
6. `farm` — `Batch` + `BirdMovement` + `post_bird_movement` + `acquire_batch_lock` + `create_batch` + `change_batch_status`, built together because `create_batch` can post the first placement (§5.3). Checks that need later records are added with them: quarantine at step 9 (the `COMPLETED` rule) and confirmed sales at step 12 (the `CANCELLED` rule)
7. (built together with step 6; the number is kept so the later steps keep theirs)
8. `farm` — `MortalityRecord` + `record_mortality` (normal case) + `void_mortality` + `adjust_stock`
9. `farm` — `QuarantineEvent` + `quarantine_stock` / `start_quarantine` / `void_quarantine` / `release_quarantine`, then add the from-quarantine option to `record_mortality`
10. `sales` — `Sale` + `create_draft_sale` + `update_draft_sale`
11. `sales` — `SaleItem` + `add_sale_item` + `update_sale_item` + `remove_sale_item`
12. `finance` — `PeriodLock` + `set_lock_date`, then `sales` — `confirm_sale`
13. `finance` — `FinancialAccount` + `create_financial_account` / `update_financial_account` / `deactivate_financial_account` + `acquire_account_lock`
14. `finance` — `FinancialTransaction` + `Payment` + `record_customer_payment`
15. `finance` — `record_refund` + `void_payment`
16. `sales` — `SaleReturn` / `SaleReturnItem` + `record_return` + `void_return`
17. `sales` — `SaleAdjustment` + `record_sale_adjustment` + `void_sale_adjustment` (it uses the outstanding balance and links to returns, so it comes after steps 14–16)
18. `sales` — `cancel_sale` (it checks payments, refunds, returns and adjustments, so it comes after steps 14–17)
19. `sales` and `finance` — `CustomerOpeningBalance` + `record_opening_balance` / `void_opening_balance` (in `sales`), `record_opening_balance_payment` (in `finance`), and the rule that a `Payment` points at exactly one of a sale or an opening balance. It needs payments (step 14) and customers (step 4), so it sits after the other sales steps
20. `finance` — `Expense` + `record_expense` + `void_expense`
21. `finance` — `Transfer` + `execute_transfer` + `void_transfer`
22. Cross-app wiring review (confirm every service-to-service call listed above is actually routed through the named service, never a direct model write, and that every user-facing mutating service starts with `authorize()`)
23. Derived-value functions (all of §§3–8's "Derived Properties" sections) and their bulk versions in each app's selectors (§1.3.2)
24. `check_integrity` command (§2.4.8)
25. Business-rule/invariant tests, keyed to §10's acceptance scenario (including every refused step), a fixed-figure regression test for every derived formula (§2.1, principle 3), a random-sequence test of the stock and money rules, and a permission test per role, and per pair of roles that are commonly combined, against the §3.4.5 matrix
26. Screens — each app's `views.py` and `urls.py` wired to its own services per §1.1 and §1.2, with its templates under `web/templates/<app>/`, and the central pages and base layout in `web` (every create form sends a `request_key`)
27. Move from Excel (§9.1): a cutover snapshot, not the full history. Only open data comes in: customers, financial accounts with their opening balances (`opening_date` = cutover day), each running batch (its true placed quantity and start date, then one `ADJUSTMENT` for birds already gone and one mortality record for deaths so far, both dated on cutover day), and each customer's unpaid balance as one opening balance (`record_opening_balance`, then payments through `record_opening_balance_payment`). Closed batches, past sales and past expenses stay in the Excel archive, so the no-backdating rules of §2.4.2 never need an exception. Everything goes in through the services. Then reconcile counts and balances against the spreadsheet, and run both side by side for a few weeks.
28. API layer (after the demo) — the shared error handler, pagination and token authentication, then each app's `api_views.py`, `serializers.py` and `api_urls.py` (§1.3.5 to §1.3.7)
29. Chat channels, then the agent (after the API layer; planned in §9.4). Not part of V1.

Core milestone chain: **Customer → Sale → Inventory → Payment → Finance → Audit**, with Batch/Mortality/Quarantine underneath Inventory, and returns, refunds and adjustments built on top of that chain.

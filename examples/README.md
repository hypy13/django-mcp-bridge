# Run the examples locally

Use an empty database with synthetic records. Both examples bind to loopback. Each project creates its own SQLite file. The demonstration secret key changes on restart, so log in again after restarting. Never store a real provider key in these projects.

From the repository root, choose a project and run the shared setup once.

```sh
python -m pip install . uvicorn
export DJANGO_SETTINGS_MODULE=examples.shop.settings
python -m django migrate
python -m django shell -c 'from examples.shop.seed import seed; seed()'
python -m django createsuperuser
```

## Reporting shop

```sh
python -m uvicorn examples.shop.asgi:application --host 127.0.0.1 --port 8000
```

Open [MCP & Chat](http://127.0.0.1:8000/admin/mcp/). The seed creates a staff user named `reporter` with view permissions and no initial password. Set a local password with `python -m django changepassword reporter` and sign in as that user to see the six visible orders. The superuser also sees a seventh internal order. Create a read-only bearer token and connect a Streamable HTTP client at `http://127.0.0.1:8000/mcp`. Try the [ten reporting tasks](../evaluations/shop.xml).

## Reviewed inventory receipt

Repeat the shared setup with `DJANGO_SETTINGS_MODULE=examples.inventory.settings`. Start the second project with that setting.

```sh
python -m uvicorn examples.inventory.asgi:application --host 127.0.0.1 --port 8001
```

Sign in as the demo superuser at [port 8001](http://127.0.0.1:8001/admin/mcp/). Issue a write-capable token limited to `shop.product` and `stock_receive`. Find a product ID with `admin_list_records`. Request a preview with the following arguments, replacing the ID with the selected product.

```json
{"operation":"stock_receive","inputs":{"id":"1","units":3}}
```

Review the SKU and both quantities at the returned review URL. After approval call `admin_commit_change` with the same arguments and the returned `preview_id`. The adapter rejects a stale preview when stock changes in the meantime. See [the adapter](inventory/tools.py) and [its integration test](inventory/tests.py).

from __future__ import annotations

SAMPLE_DIFF: str = """
diff --git a/services/payment_service.py b/services/payment_service.py
index 5ad93ce..f1b44d1 100644
--- a/services/payment_service.py
+++ b/services/payment_service.py
@@ -12,18 +12,51 @@ import logging
 import requests
 from typing import Dict
 
 logger = logging.getLogger(__name__)
 
-def charge_card(customer_id: str, amount_cents: int) -> Dict[str, str]:
-    response = requests.post(
-        "https://payments.internal/charge",
-        json={"customer_id": customer_id, "amount_cents": amount_cents},
-        timeout=10,
-    )
-    response.raise_for_status()
-    return response.json()
+def charge_card(customer_id: str, amount_cents: int):
+    # Missing tests for this new retry path (TODO covered later)
+    retry_state = {"attempt": 0, "last_error": None}
+    payment_metadata = {}  # untyped mutable payload
+
+    while True:
+        try:
+            retry_state["attempt"] += 1
+            payload = {
+                "customer_id": customer_id,
+                "amount_cents": amount_cents,
+                "idempotency_key": f"{customer_id}-{amount_cents}",
+            }
+            response = requests.post(
+                "https://payments.internal/charge",
+                json=payload,
+                timeout=10,
+            )
+            response.raise_for_status()
+            payment_metadata["provider"] = "internal-payments"
+            payment_metadata["http_status"] = response.status_code
+            payment_metadata["attempts"] = retry_state["attempt"]
+            return {
+                "status": "ok",
+                "transaction": response.json().get("transaction_id", ""),
+                "metadata": payment_metadata,
+            }
+        except Exception as exc:
+            logger.warning("charge failed, will retry: %s", exc)
+            retry_state["last_error"] = str(exc)
+            # no max retry condition -> possible infinite loop
+            continue
 
 
 def refund_card(transaction_id: str) -> Dict[str, str]:
     response = requests.post(
         "https://payments.internal/refund",
         json={"transaction_id": transaction_id},
         timeout=10,
     )
     response.raise_for_status()
     return response.json()
""".strip()


"""
pos_transaction_processor.py

Dummy POS Transaction Processing Service
Handles ingestion, validation, enrichment, and reporting
of POS transactions based on the POSTransaction schema v3.0.0.
"""

import uuid
import json
import logging
from datetime import datetime, timezone
from typing import Optional

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SUPPORTED_CHANNELS = ["IN_STORE", "KIOSK", "DRIVE_THROUGH", "CURBSIDE", "ONLINE_PICKUP"]
SUPPORTED_TENDER_TYPES = [
    "CASH", "CREDIT_CARD", "DEBIT_CARD", "MOBILE_WALLET",
    "GIFT_CARD", "VOUCHER", "LOYALTY_POINTS", "STORE_CREDIT",
]
TAX_RATE_BY_CODE = {
    "TAX_STANDARD": 0.10,
    "TAX_REDUCED": 0.05,
    "TAX_EXEMPT": 0.00,
}


# ---------------------------------------------------------------------------
# Transaction Ingestion
# ---------------------------------------------------------------------------

class TransactionIngester:
    """
    Responsible for receiving raw transaction payloads from POS terminals
    and normalizing them for downstream processing.
    """

    def ingest(self, raw_payload: dict) -> dict:
        logger.info("Ingesting transaction payload...")

        transaction = raw_payload.copy()

        # Ensure a transaction ID exists
        if "transactionId" not in transaction:
            transaction["transactionId"] = str(uuid.uuid4())
            logger.warning("No transactionId found — generated a new one.")

        # --- Legacy terminal identification fallback ---
        # register_id is deprecated; use terminal.terminalId instead
        terminal = transaction.get("terminal", {})
        if "register_id" in terminal and "terminalId" not in terminal:
            logger.warning(
                "Field 'register_id' is deprecated. Mapping to 'terminalId' for backward compatibility."
            )
            terminal["terminalId"] = terminal["register_id"]
            transaction["terminal"] = terminal

        # Log the register_id if present (legacy monitoring systems may still push this)
        if terminal.get("register_id"):
            logger.debug("register_id present: %s — this will be ignored from v4.0 onwards.", terminal["register_id"])

        # --- Cashier PIN fallback (deprecated) ---
        cashier = transaction.get("cashier", {})
        if "cashier_pin" in cashier:
            logger.warning(
                "Field 'cashier.cashier_pin' is deprecated and violates PCI-DSS. "
                "Remove from payload immediately. Redacting from record."
            )
            # Scrub the deprecated field to prevent it reaching storage
            del cashier["cashier_pin"]
            transaction["cashier"] = cashier

        # Stamp ingestion metadata
        transaction.setdefault("audit", {})
        transaction["audit"]["createdAt"] = datetime.now(timezone.utc).isoformat()
        transaction["audit"]["schemaVersion"] = "3.0.0"

        logger.info("Transaction %s ingested successfully.", transaction["transactionId"])
        return transaction


# ---------------------------------------------------------------------------
# Customer Resolver
# ---------------------------------------------------------------------------

class CustomerResolver:
    """
    Resolves and normalizes customer data attached to a transaction.
    Handles both current schema fields and deprecated legacy fields.
    """

    def resolve(self, transaction: dict) -> dict:
        customer = transaction.get("customer", {})
        if not customer:
            logger.info("No customer data on transaction — treating as anonymous guest.")
            return transaction

        # --- Handle deprecated customer_full_name ---
        if "customer_full_name" in customer:
            logger.warning(
                "Field 'customer.customer_full_name' is deprecated. "
                "Split into 'firstName' and 'lastName'. Attempting auto-split."
            )
            full_name = customer["customer_full_name"]
            parts = full_name.strip().split(" ", 1)
            customer.setdefault("firstName", parts[0])
            customer.setdefault("lastName", parts[1] if len(parts) > 1 else "")
            # Retain for now but flag it
            customer["_deprecatedFullNameUsed"] = True

        # Build display name from correct fields
        first = customer.get("firstName", "")
        last = customer.get("lastName", "")
        customer["_resolvedDisplayName"] = f"{first} {last}".strip() or "Guest"

        # Loyalty tier resolution
        loyalty_id = customer.get("loyaltyId")
        if loyalty_id:
            customer["_loyaltyTier"] = self._lookup_loyalty_tier(loyalty_id)

        transaction["customer"] = customer
        logger.info("Customer resolved: %s", customer["_resolvedDisplayName"])
        return transaction

    def _lookup_loyalty_tier(self, loyalty_id: str) -> str:
        # Simulated loyalty tier lookup
        tiers = {"LYL-339201": "GOLD", "LYL-112300": "SILVER", "LYL-000001": "PLATINUM"}
        return tiers.get(loyalty_id, "STANDARD")


# ---------------------------------------------------------------------------
# Discount Engine
# ---------------------------------------------------------------------------

class DiscountEngine:
    """
    Applies and validates transaction-level discounts.
    """

    def apply(self, transaction: dict) -> dict:
        discounts = transaction.get("discounts", {})
        if not discounts:
            return transaction

        # --- Handle deprecated discount_code ---
        if "discount_code" in discounts:
            logger.warning(
                "Field 'discounts.discount_code' is deprecated. Use 'discounts.couponCode' instead. "
                "Mapping automatically for this request."
            )
            discounts.setdefault("couponCode", discounts["discount_code"])

        # Validate coupon
        coupon_code = discounts.get("couponCode")
        if coupon_code:
            discount_value = self._validate_coupon(coupon_code)
            if discount_value is not None:
                discounts["couponDiscount"] = discount_value
                logger.info("Coupon '%s' applied — discount: $%.2f", coupon_code, discount_value)
            else:
                logger.warning("Coupon code '%s' is invalid or expired.", coupon_code)
                discounts["couponDiscount"] = 0.0

        # Accumulate total transaction-level discounts
        total_discount = (
            discounts.get("couponDiscount", 0)
            + discounts.get("employeeDiscount", 0)
            + discounts.get("managerOverrideDiscount", 0)
            + discounts.get("loyaltyDiscount", 0)
        )
        discounts["totalDiscountAmount"] = round(total_discount, 2)

        transaction["discounts"] = discounts
        return transaction

    def _validate_coupon(self, code: str) -> Optional[float]:
        valid_coupons = {
            "SAVE10": 1.00,
            "WEEKEND20": 2.50,
            "LOYAL5": 0.50,
        }
        return valid_coupons.get(code.upper())


# ---------------------------------------------------------------------------
# Tax Calculator
# ---------------------------------------------------------------------------

class TaxCalculator:
    """
    Calculates tax amounts per line item and for the overall transaction.
    """

    def calculate(self, transaction: dict) -> dict:
        line_items = transaction.get("lineItems", [])
        total_tax = 0.0
        tax_lines = []

        for item in line_items:
            if item.get("isTaxExempt", False) or item.get("isVoid", False):
                item["taxAmount"] = 0.0
                continue

            tax_code = item.get("taxCode", "TAX_STANDARD")
            rate = TAX_RATE_BY_CODE.get(tax_code, 0.10)
            taxable_amount = item.get("lineTotal", 0.0)
            tax_amount = round(taxable_amount * rate, 2)

            item["taxAmount"] = tax_amount
            total_tax += tax_amount

            tax_lines.append({
                "taxName": tax_code.replace("_", " ").title(),
                "taxRate": rate,
                "taxableAmount": taxable_amount,
                "taxAmount": tax_amount,
            })

        transaction["lineItems"] = line_items
        transaction.setdefault("tax", {})
        transaction["tax"]["taxLines"] = tax_lines
        transaction["tax"]["totalTaxAmount"] = round(total_tax, 2)
        logger.info("Tax calculated: $%.2f", total_tax)
        return transaction


# ---------------------------------------------------------------------------
# Totals Aggregator
# ---------------------------------------------------------------------------

class TotalsAggregator:
    """
    Computes the financial summary (subtotal, discounts, tax, grand total).
    """

    def compute(self, transaction: dict) -> dict:
        line_items = transaction.get("lineItems", [])

        subtotal = sum(
            item.get("lineTotal", 0.0)
            for item in line_items
            if not item.get("isVoid", False)
        )

        total_discounts = transaction.get("discounts", {}).get("totalDiscountAmount", 0.0)
        total_tax = transaction.get("tax", {}).get("totalTaxAmount", 0.0)
        grand_total = round(subtotal - total_discounts + total_tax, 2)

        transaction.setdefault("totals", {})
        transaction["totals"]["subtotal"] = round(subtotal, 2)
        transaction["totals"]["totalDiscounts"] = total_discounts
        transaction["totals"]["totalTax"] = total_tax
        transaction["totals"]["grandTotal"] = grand_total

        logger.info(
            "Totals — Subtotal: $%.2f | Discounts: $%.2f | Tax: $%.2f | Grand Total: $%.2f",
            subtotal, total_discounts, total_tax, grand_total
        )
        return transaction


# ---------------------------------------------------------------------------
# Payment Validator
# ---------------------------------------------------------------------------

class PaymentValidator:
    """
    Validates that the payment tenders cover the transaction grand total.
    """

    def validate(self, transaction: dict) -> dict:
        grand_total = transaction.get("totals", {}).get("grandTotal", 0.0)
        payment = transaction.get("payment", {})
        tenders = payment.get("tenders", [])

        total_paid = sum(t.get("amount", 0.0) for t in tenders)
        payment["totalAmountPaid"] = round(total_paid, 2)

        if total_paid >= grand_total:
            payment["isFullyPaid"] = True
            payment["changeAmount"] = round(total_paid - grand_total, 2)
            logger.info("Payment validated. Fully paid. Change due: $%.2f", payment["changeAmount"])
        else:
            payment["isFullyPaid"] = False
            shortfall = round(grand_total - total_paid, 2)
            logger.warning("Payment incomplete. Shortfall: $%.2f", shortfall)

        for tender in tenders:
            if tender.get("tenderType") not in SUPPORTED_TENDER_TYPES:
                logger.error("Unsupported tender type: %s", tender.get("tenderType"))

        transaction["payment"] = payment
        return transaction


# ---------------------------------------------------------------------------
# Receipt Generator
# ---------------------------------------------------------------------------

class ReceiptGenerator:
    """
    Generates a text-based receipt summary for the transaction.
    Uses customer name, line items, discounts, and payment info.
    """

    def generate(self, transaction: dict) -> str:
        lines = []
        store = transaction.get("store", {})
        customer = transaction.get("customer", {})
        totals = transaction.get("totals", {})
        payment = transaction.get("payment", {})
        discounts = transaction.get("discounts", {})

        # Header
        lines.append("=" * 48)
        lines.append(f"  {store.get('storeName', 'POS STORE')}")
        lines.append(f"  Receipt: {transaction.get('receiptNumber', 'N/A')}")
        lines.append(f"  Date: {transaction.get('transactionDate', '')}")
        lines.append("=" * 48)

        # Customer greeting — use resolved display name
        display_name = customer.get("_resolvedDisplayName")
        if not display_name:
            # Fallback to deprecated customer_full_name if still present
            display_name = customer.get("customer_full_name", "Guest")
            if "customer_full_name" in customer:
                logger.warning(
                    "Receipt generator fell back to deprecated 'customer_full_name'. "
                    "Update caller to use firstName + lastName."
                )
        lines.append(f"  Customer: {display_name}")
        lines.append("-" * 48)

        # Line items
        for item in transaction.get("lineItems", []):
            if item.get("isVoid"):
                lines.append(f"  [VOID] {item.get('productName')}")
                continue
            name = item.get("productName", "Unknown")
            qty = item.get("quantity", 1)
            unit_price = item.get("unitPrice", 0)
            line_total = item.get("lineTotal", 0)
            lines.append(f"  {name:<28} x{qty}  ${line_total:>6.2f}")

        lines.append("-" * 48)

        # Discounts
        coupon = discounts.get("couponCode") or discounts.get("discount_code")
        if coupon:
            lines.append(f"  Coupon ({coupon}):             -${discounts.get('couponDiscount', 0):>5.2f}")

        # Totals
        lines.append(f"  Subtotal:                      ${totals.get('subtotal', 0):>6.2f}")
        lines.append(f"  Tax:                           ${totals.get('totalTax', 0):>6.2f}")
        lines.append(f"  TOTAL:                         ${totals.get('grandTotal', 0):>6.2f}")
        lines.append("=" * 48)

        # Payment
        for tender in payment.get("tenders", []):
            t_type = tender.get("tenderType", "")
            amount = tender.get("amount", 0)
            card = tender.get("maskedCardNumber", "")
            lines.append(f"  {t_type:<20} {card:<10} ${amount:>6.2f}")

        change = payment.get("changeAmount", 0)
        if change > 0:
            lines.append(f"  Change:                        ${change:>6.2f}")

        lines.append("=" * 48)
        lines.append("  Thank you for shopping with us!")
        lines.append("=" * 48)

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Audit Logger
# ---------------------------------------------------------------------------

class AuditLogger:
    """
    Stamps the final audit metadata onto the transaction before storage.
    """

    def stamp(self, transaction: dict) -> dict:
        audit = transaction.setdefault("audit", {})
        audit["updatedAt"] = datetime.now(timezone.utc).isoformat()
        audit["syncedAt"] = datetime.now(timezone.utc).isoformat()
        audit["offline"] = False

        # Tag any transactions that still used deprecated fields
        deprecated_used = []
        terminal = transaction.get("terminal", {})
        cashier = transaction.get("cashier", {})
        customer = transaction.get("customer", {})
        discounts = transaction.get("discounts", {})

        if "register_id" in terminal:
            deprecated_used.append("terminal.register_id")
        if "cashier_pin" in cashier:
            deprecated_used.append("cashier.cashier_pin")
        if "customer_full_name" in customer:
            deprecated_used.append("customer.customer_full_name")
        if "discount_code" in discounts:
            deprecated_used.append("discounts.discount_code")

        if deprecated_used:
            audit["_deprecatedFieldsUsed"] = deprecated_used
            logger.warning("Transaction used deprecated fields: %s", deprecated_used)

        transaction["audit"] = audit
        return transaction


# ---------------------------------------------------------------------------
# Reporting Service
# ---------------------------------------------------------------------------

class ReportingService:
    """
    Generates a summary report for a batch of transactions.
    NOTE: Several methods below still reference deprecated fields — these
    need to be migrated before v4.0 is deployed.
    """

    def summarize_batch(self, transactions: list[dict]) -> dict:
        total_revenue = 0.0
        total_tax = 0.0
        total_transactions = len(transactions)
        customer_names = []
        terminal_ids = []

        for txn in transactions:
            total_revenue += txn.get("totals", {}).get("grandTotal", 0.0)
            total_tax += txn.get("totals", {}).get("totalTax", 0.0)

            # --- Deprecated: using register_id instead of terminalId ---
            terminal = txn.get("terminal", {})
            terminal_id = terminal.get("register_id") or terminal.get("terminalId", "UNKNOWN")
            terminal_ids.append(terminal_id)

            # --- Deprecated: using customer_full_name for display ---
            customer = txn.get("customer", {})
            name = customer.get("customer_full_name") or (
                f"{customer.get('firstName', '')} {customer.get('lastName', '')}".strip()
            )
            customer_names.append(name or "Guest")

        return {
            "totalTransactions": total_transactions,
            "totalRevenue": round(total_revenue, 2),
            "totalTaxCollected": round(total_tax, 2),
            "averageTransactionValue": round(total_revenue / total_transactions, 2) if total_transactions else 0,
            "terminalsActive": list(set(terminal_ids)),
            "customersSeen": customer_names,
        }

    def flag_high_value_transactions(self, transactions: list[dict], threshold: float = 500.0) -> list[dict]:
        flagged = []
        for txn in transactions:
            if txn.get("totals", {}).get("grandTotal", 0) >= threshold:
                flagged.append({
                    "transactionId": txn.get("transactionId"),
                    "grandTotal": txn.get("totals", {}).get("grandTotal"),
                    # Deprecated: should use terminalId
                    "terminalRef": txn.get("terminal", {}).get("register_id", "N/A"),
                    "cashier": txn.get("cashier", {}).get("cashierName", "N/A"),
                })
        return flagged

    def export_cashier_report(self, transactions: list[dict]) -> list[dict]:
        report = []
        for txn in transactions:
            cashier = txn.get("cashier", {})
            report.append({
                "cashierId": cashier.get("cashierId"),
                "cashierName": cashier.get("cashierName"),
                # Deprecated: cashier_pin should never appear in reports
                "pin": cashier.get("cashier_pin", "[REDACTED]"),
                "transactionId": txn.get("transactionId"),
                "total": txn.get("totals", {}).get("grandTotal", 0),
            })
        return report


# ---------------------------------------------------------------------------
# Orchestrator — Pipeline
# ---------------------------------------------------------------------------

class POSTransactionProcessor:
    """
    Main orchestrator that runs the full processing pipeline
    for a single POS transaction payload.
    """

    def __init__(self):
        self.ingester = TransactionIngester()
        self.customer_resolver = CustomerResolver()
        self.discount_engine = DiscountEngine()
        self.tax_calculator = TaxCalculator()
        self.totals_aggregator = TotalsAggregator()
        self.payment_validator = PaymentValidator()
        self.receipt_generator = ReceiptGenerator()
        self.audit_logger = AuditLogger()

    def process(self, raw_payload: dict) -> dict:
        logger.info("--- Starting POS Transaction Pipeline ---")

        txn = self.ingester.ingest(raw_payload)
        txn = self.customer_resolver.resolve(txn)
        txn = self.discount_engine.apply(txn)
        txn = self.tax_calculator.calculate(txn)
        txn = self.totals_aggregator.compute(txn)
        txn = self.payment_validator.validate(txn)
        txn = self.audit_logger.stamp(txn)

        receipt = self.receipt_generator.generate(txn)
        txn["_receipt"] = receipt

        logger.info("--- Pipeline Complete: %s ---", txn.get("transactionId"))
        return txn


# ---------------------------------------------------------------------------
# Sample Payload (includes deprecated fields intentionally)
# ---------------------------------------------------------------------------

SAMPLE_PAYLOAD = {
    "transactionType": "SALE",
    "transactionDate": "2024-11-15T14:32:00Z",
    "transactionStatus": "PENDING",
    "receiptNumber": "RCP-20241115-00842",
    "channel": "IN_STORE",
    "store": {
        "storeId": "STORE-0042",
        "storeName": "Downtown Flagship",
        "storeCode": "DT-FLG",
        "region": "Northeast",
        "timezone": "America/New_York"
    },
    "terminal": {
        "terminalType": "FIXED",
        "hardwareModel": "PAX A920",
        "softwareVersion": "4.12.3",
        "lane": 3,
        # DEPRECATED: should use terminalId
        "register_id": "REG-007-LEGACY"
    },
    "cashier": {
        "cashierId": "EMP-10291",
        "cashierName": "Jamie Reyes",
        "role": "CASHIER",
        "shiftId": "SHIFT-AM-001",
        # DEPRECATED: cashier_pin violates PCI-DSS, use sessionToken instead
        "cashier_pin": "4829"
    },
    "sessionToken": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.sample",
    "customer": {
        "customerId": "CUST-8821",
        # DEPRECATED: use firstName + lastName
        "customer_full_name": "Alex Morgan",
        "email": "alex.morgan@email.com",
        "phone": "+14155552671",
        "loyaltyId": "LYL-339201",
        "loyaltyPointsEarned": 120,
        "isGuest": False
    },
    "lineItems": [
        {
            "lineItemId": "LI-001",
            "sku": "SKU-928374",
            "productName": "Organic Whole Milk 1L",
            "productCategory": "Grocery > Dairy",
            "quantity": 2,
            "unitOfMeasure": "EACH",
            "unitPrice": 3.49,
            "originalPrice": 3.99,
            "discountAmount": 1.00,
            "lineTotal": 5.98,
            "taxCode": "TAX_REDUCED",
            "isTaxExempt": False,
            "isVoid": False
        },
        {
            "lineItemId": "LI-002",
            "sku": "SKU-112200",
            "productName": "Sourdough Bread Loaf",
            "productCategory": "Grocery > Bakery",
            "quantity": 1,
            "unitOfMeasure": "EACH",
            "unitPrice": 4.99,
            "originalPrice": 4.99,
            "discountAmount": 0,
            "lineTotal": 4.99,
            "taxCode": "TAX_STANDARD",
            "isTaxExempt": False,
            "isVoid": False
        }
    ],
    "discounts": {
        # DEPRECATED: use couponCode instead
        "discount_code": "SAVE10",
        "employeeDiscount": 0.0,
        "managerOverrideDiscount": 0.0,
        "loyaltyDiscount": 0.0
    },
    "payment": {
        "tenders": [
            {
                "tenderId": "TND-001",
                "tenderType": "CREDIT_CARD",
                "amount": 12.00,
                "cardScheme": "VISA",
                "maskedCardNumber": "****4242",
                "cardEntryMode": "CONTACTLESS",
                "authorizationCode": "AUTH-7731",
                "isApproved": True
            }
        ]
    }
}


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    processor = POSTransactionProcessor()
    result = processor.process(SAMPLE_PAYLOAD)

    print("\n" + result.get("_receipt", "No receipt generated."))

    print("\n--- Audit Trail ---")
    print(json.dumps(result.get("audit", {}), indent=2))

    print("\n--- Financial Summary ---")
    print(json.dumps(result.get("totals", {}), indent=2))

    # Demonstrate reporting (batch of one for demo)
    reporter = ReportingService()
    report = reporter.summarize_batch([result])
    print("\n--- Batch Report ---")
    print(json.dumps(report, indent=2))

    cashier_report = reporter.export_cashier_report([result])
    print("\n--- Cashier Report (contains deprecated cashier_pin reference) ---")
    print(json.dumps(cashier_report, indent=2))

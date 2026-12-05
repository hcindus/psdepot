#!/usr/bin/env python3
"""
PSDEPOT Payment Server v2.1
Stripe PaymentIntent endpoint with LIVE CA tax rates from CDTFA
"""

from flask import Flask, request, jsonify
from flask_cors import CORS
import stripe
import json
import os
import sys
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta

app = Flask(__name__)
CORS(app, origins=["https://myl0nr0s.cloud", "http://myl0nr0s.cloud", "http://localhost", "https://psdepot.com", "https://www.psdepot.com"])

# Import tax manager (with fallback)
try:
    from tax_updater import tax_manager
    TAX_MANAGER_AVAILABLE = True
    print("✅ Tax manager loaded with live CDTFA API")
except ImportError as e:
    print(f"⚠️ Tax manager not available: {e}")
    TAX_MANAGER_AVAILABLE = False
    tax_manager = None

# Stripe Configuration
STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY', 'sk_test_placeholder')
STRIPE_PUBLISHABLE_KEY = os.environ.get('STRIPE_PUBLISHABLE_KEY', 'pk_test_placeholder')
STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET', 'whsec_placeholder')
stripe.api_key = STRIPE_SECRET_KEY

# Twilio Configuration (for phone lookup)
TWILIO_ACCOUNT_SID = os.environ.get('TWILIO_ACCOUNT_SID', '')
TWILIO_AUTH_TOKEN = os.environ.get('TWILIO_AUTH_TOKEN', '')

# Shipping rate
SHIPPING_RATE_CENTS = 1772  # $17.72 per item

# Flat tax rate — Captain decision (2026-12-05): 9% flat on products.
# Replaces the CDTFA variable-rate lookup so the website matches the phone desk's
# order_processor (which uses tax_rate 0.09). Labor/travel are excluded upstream.
TAX_RATE = 0.09

# Legacy CA tax rates (kept for reference only — no longer used for billing)
CA_TAX_RATES = {
    'LOS ANGELES': 0.0975,    # 9.75%
    'SAN FRANCISCO': 0.0875,  # 8.75%
    'SAN DIEGO': 0.0775,      # 7.75%
    'ORANGE': 0.0775,         # 7.75%
    'SANTA_CLARA': 0.0913,    # 9.125%
    'ALAMEDA': 0.1025,        # 10.25%
    'SACRAMENTO': 0.081,      # 8.1%
    'RIVERSIDE': 0.0775,      # 7.75%
    'DEFAULT_CA': 0.0725,     # 7.25% base
}

def get_tax_rate(state='', city='', county='', zip_code=''):
    """Flat 9% tax on products (aligns website with the phone desk)."""
    return TAX_RATE

def send_order_email(order_data, email_type='confirmation'):
    """Send order confirmation email"""
    try:
        smtp_host = os.environ.get('SMTP_HOST', 'smtp.hostinger.com')
        smtp_port = int(os.environ.get('SMTP_PORT', 587))
        smtp_user = os.environ.get('SMTP_USER', 'miles@myl0nr0s.cloud')
        smtp_pass = os.environ.get('SMTP_PASS', '')
        
        if not smtp_pass:
            print("SMTP password not configured, skipping email")
            return
        
        recipients = ['antonio.hudnall@gmail.com', 'performacedepot@gmail.com', 'info@psdepot.com']
        if order_data.get('customer_email'):
            recipients.append(order_data['customer_email'])
        
        if email_type == 'confirmation':
            subject = f"PSDEPOT Order Confirmation - {order_data.get('order_id', 'Unknown')}"
            body = f"""
New Order Received - Performance Supply Depot LLC

Order ID: {order_data.get('order_id', 'N/A')}
Date: {order_data.get('order_date', datetime.now().isoformat())}
Customer: {order_data.get('customer_name', 'N/A')}
Email: {order_data.get('customer_email', 'N/A')}
Phone: {order_data.get('customer_phone', 'N/A')}

--- ORDER DETAILS ---
{order_data.get('items_summary', 'N/A')}

--- FINANCIAL ---
Subtotal: ${order_data.get('subtotal', 0)/100:.2f}
Shipping: ${order_data.get('shipping', 0)/100:.2f} (Non-taxable)
Tax: ${order_data.get('tax', 0)/100:.2f} ({order_data.get('tax_rate_display', '0%')} CA)
Total: ${order_data.get('total', 0)/100:.2f}

--- SHIPPING ADDRESS ---
{order_data.get('shipping_address_formatted', 'N/A')}

--- BILLING ADDRESS ---
{order_data.get('billing_address_formatted', 'N/A')}

Payment Status: {order_data.get('payment_status', 'pending')}
            """
        else:
            subject = f"PSDEPOT Payment Failed - {order_data.get('order_id', 'Unknown')}"
            body = f"""Payment Failed - Order {order_data.get('order_id', 'N/A')}"""
        
        msg = MIMEMultipart()
        msg['From'] = smtp_user
        msg['To'] = ', '.join(recipients)
        msg['Subject'] = subject
        msg.attach(MIMEText(body, 'plain'))
        
        server = smtplib.SMTP(smtp_host, smtp_port)
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)
        server.quit()
        print(f"Email sent: {subject}")
        
    except Exception as e:
        print(f"Email error: {e}")

@app.route('/api/health', methods=['GET'])
def health_check():
    return jsonify({
        'status': 'ok',
        'timestamp': datetime.utcnow().isoformat(),
        'stripe_mode': 'live' if STRIPE_SECRET_KEY.startswith('sk_live') else 'test',
        'live_tax_api': TAX_MANAGER_AVAILABLE,
        'version': '2.1'
    })

@app.route('/api/config', methods=['GET'])
def get_config():
    return jsonify({
        'publishableKey': STRIPE_PUBLISHABLE_KEY,
        'shippingRate': SHIPPING_RATE_CENTS / 100,
        'currency': 'usd',
        'live_tax_api': TAX_MANAGER_AVAILABLE
    })

@app.route('/api/create-payment-intent', methods=['POST'])
def create_payment_intent():
    try:
        data = request.json
        items = data.get('items', [])
        shipping_address = data.get('shipping_address', {})
        billing_address = data.get('billing_address', {})
        customer_email = data.get('email', '')
        customer_phone = data.get('phone', '')
        customer_name = data.get('name', '')
        customer_company = data.get('company', '')
        
        if not items:
            return jsonify({'error': 'Cart is empty'}), 400
        
        subtotal_cents = sum(item.get('priceCents', item.get('price', 0)) * item.get('quantity', 1) for item in items)
        total_quantity = sum(item.get('quantity', 1) for item in items)
        shipping_cents = total_quantity * SHIPPING_RATE_CENTS
        
        # Calculate live tax
        shipping_state = shipping_address.get('state', '').upper()
        shipping_city = shipping_address.get('city', '')
        shipping_county = shipping_address.get('county', '')
        shipping_zip = shipping_address.get('zip', '')
        
        tax_rate = get_tax_rate(shipping_state, shipping_city, shipping_county, shipping_zip)
        tax_cents = int(subtotal_cents * tax_rate)  # Tax on subtotal only
        total_cents = subtotal_cents + shipping_cents + tax_cents
        
        if total_cents < 50:
            return jsonify({'error': 'Minimum order is $0.50'}), 400
        
        metadata = {
            'customer_email': customer_email,
            'customer_phone': customer_phone,
            'customer_name': customer_name,
            'company': customer_company,
            'shipping_address': json.dumps(shipping_address),
            'billing_address': json.dumps(billing_address),
            'items': json.dumps([{'id': i.get('id', i.get('sku', 'unknown')), 'name': i.get('name', 'Unknown'), 'qty': i.get('quantity', 1)} for i in items]),
            'subtotal_cents': str(subtotal_cents),
            'shipping_cents': str(shipping_cents),
            'tax_cents': str(tax_cents),
            'tax_rate': str(tax_rate),
            'total_quantity': str(total_quantity),
            'order_date': datetime.utcnow().isoformat()
        }
        
        payment_intent = stripe.PaymentIntent.create(
            amount=total_cents,
            currency='usd',
            automatic_payment_methods={'enabled': True},
            metadata=metadata,
            receipt_email=customer_email if customer_email else None,
            shipping={
                'name': shipping_address.get('name', ''),
                'address': {
                    'line1': shipping_address.get('line1', ''),
                    'line2': shipping_address.get('line2', ''),
                    'city': shipping_address.get('city', ''),
                    'state': shipping_address.get('state', ''),
                    'postal_code': shipping_address.get('zip', ''),
                    'country': shipping_address.get('country', 'US'),
                },
                'phone': customer_phone
            } if shipping_address else None
        )
        
        return jsonify({
            'clientSecret': payment_intent.client_secret,
            'paymentIntentId': payment_intent.id,
            'amount': total_cents,
            'breakdown': {
                'subtotal': subtotal_cents,
                'shipping': shipping_cents,
                'tax': tax_cents,
                'tax_rate': tax_rate,
                'total': total_cents
            }
        })
        
    except stripe.error.StripeError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        print(f"Payment error: {e}")
        return jsonify({'error': 'Internal server error'}), 500

@app.route('/api/calculate-tax', methods=['POST'])
def calculate_tax():
    data = request.json
    subtotal = data.get('subtotal', 0)
    shipping = data.get('shipping', 0)
    address = data.get('address', {})
    
    state = address.get('state', '').upper()
    city = address.get('city', '')
    county = address.get('county', '')
    zip_code = address.get('zip', '')
    
    tax_rate = get_tax_rate(state, city, county, zip_code)
    tax_amount = int(subtotal * tax_rate)
    
    return jsonify({
        'tax_rate': tax_rate,
        'tax_amount': tax_amount,
        'taxable_amount': subtotal,
        'non_taxable_amount': shipping,
        'state': state,
        'live_api': TAX_MANAGER_AVAILABLE and tax_manager is not None
    })

@app.route('/webhook/stripe', methods=['POST'])
def stripe_webhook():
    payload = request.data
    sig_header = request.headers.get('stripe-signature')
    
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET)
    except ValueError:
        return jsonify({'error': 'Invalid payload'}), 400
    except stripe.error.SignatureVerificationError:
        return jsonify({'error': 'Invalid signature'}), 400
    
    if event['type'] == 'payment_intent.succeeded':
        payment_intent = event['data']['object']
        metadata = payment_intent.get('metadata', {})
        
        order_data = {
            'order_id': payment_intent['id'],
            'payment_status': 'succeeded',
            'customer_email': metadata.get('customer_email', ''),
            'customer_phone': metadata.get('customer_phone', ''),
            'customer_name': metadata.get('customer_name', ''),
            'subtotal': int(metadata.get('subtotal_cents', 0)),
            'shipping': int(metadata.get('shipping_cents', 0)),
            'tax': int(metadata.get('tax_cents', 0)),
            'tax_rate_display': f"{float(metadata.get('tax_rate', 0)) * 100:.2f}%",
            'total': payment_intent['amount'],
            'order_date': metadata.get('order_date', datetime.now().isoformat()),
            'items_summary': metadata.get('items', ''),
            'shipping_address_formatted': metadata.get('shipping_address', ''),
            'billing_address_formatted': metadata.get('billing_address', '')
        }
        
        send_order_email(order_data, 'confirmation')
        print(f"✅ Order {order_data['order_id']} confirmed")
        
    elif event['type'] == 'payment_intent.payment_failed':
        payment_intent = event['data']['object']
        order_data = {
            'order_id': payment_intent['id'],
            'payment_status': 'failed',
            'customer_email': payment_intent.get('receipt_email', ''),
            'total': payment_intent['amount']
        }
        send_order_email(order_data, 'failed')
        print(f"❌ Order {order_data['order_id']} failed")
    
    return jsonify({'status': 'success'}), 200

if __name__ == '__main__':
    print(f"🚀 Payment Server v2.1 starting...")
    print(f"   Stripe mode: {'LIVE' if STRIPE_SECRET_KEY.startswith('sk_live') else 'TEST'}")
    print(f"   Live tax API: {TAX_MANAGER_AVAILABLE}")
    app.run(host='127.0.0.1', port=4242, debug=False)

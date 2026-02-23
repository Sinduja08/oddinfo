from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import pandas as pd
import smtplib
import dns.resolver
import re
import asyncio
import io
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
from typing import List, Optional
import logging
import time
import socket
import base64

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="Email Marketing API")

# Enable CORS for frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ===================== HEALTH CHECK =====================
@app.get("/api/health")
async def health_check():
    """Health check endpoint - to verify backend is running"""
    return {"status": "ok", "message": "Server is running", "timestamp": time.time()}

# ===================== EMAIL VALIDATION =====================
def check_email_smtp(email: str):
    """Check email via SMTP"""
    try:
        domain = email.split('@')[1]
        
        # Get MX records
        try:
            records = dns.resolver.resolve(domain, 'MX')
            mx_record = str(records[0].exchange)
        except:
            return {"valid": False, "reason": "No MX records"}
        
        # SMTP check (simplified)
        try:
            server = smtplib.SMTP(timeout=5)
            server.connect(mx_record)
            server.helo()
            server.mail('test@example.com')
            code, message = server.rcpt(email)
            server.quit()
            
            if code == 250:
                return {"valid": True}
            else:
                return {"valid": False, "reason": "SMTP rejected"}
        except Exception as e:
            return {"valid": False, "reason": str(e)[:50]}
    except Exception as e:
        return {"valid": False, "reason": str(e)[:50]}

@app.post("/api/validate")
async def validate_emails(
    file: UploadFile = File(...),
    email_column: str = Form("email"),
    do_smtp: bool = Form(False),
    workers: int = Form(5)
):
    """Validate emails from uploaded file"""
    try:
        # Read file
        contents = await file.read()
        logger.info(f"Processing file: {file.filename}, size: {len(contents)} bytes")
        
        # Parse based on file type
        if file.filename.endswith('.csv'):
            df = pd.read_csv(io.BytesIO(contents))
        elif file.filename.endswith(('.xlsx', '.xls')):
            df = pd.read_excel(io.BytesIO(contents))
        else:
            # Assume text file with one email per line
            content = contents.decode('utf-8')
            emails = [line.strip() for line in content.split('\n') if line.strip()]
            df = pd.DataFrame({email_column: emails})
        
        # Check if column exists
        if email_column not in df.columns:
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": f"Column '{email_column}' not found. Available columns: {list(df.columns)}"}
            )
        
        # Get unique emails
        emails = df[email_column].dropna().unique().tolist()
        emails = [str(e).lower().strip() for e in emails if '@' in str(e)]
        
        logger.info(f"Found {len(emails)} emails to validate")
        
        results = []
        valid_count = 0
        invalid_count = 0
        risky_count = 0
        
        # Validate each email
        for email in emails[:100]:  # Limit for performance
            # Parse domain
            domain = email.split('@')[1] if '@' in email else ''
            
            # Basic format validation
            if not re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', email):
                results.append({
                    "email": email,
                    "email_type": "Invalid",
                    "domain": domain,
                    "has_mx": False,
                    "reason": "Invalid format"
                })
                invalid_count += 1
                continue
            
            # Check MX records
            has_mx = False
            try:
                dns.resolver.resolve(domain, 'MX')
                has_mx = True
            except:
                pass
            
            # Determine status
            if has_mx:
                results.append({
                    "email": email,
                    "email_type": "Valid",
                    "domain": domain,
                    "has_mx": True
                })
                valid_count += 1
            else:
                results.append({
                    "email": email,
                    "email_type": "Risky",
                    "domain": domain,
                    "has_mx": False,
                    "reason": "No MX records"
                })
                risky_count += 1
        
        return {
            "success": True,
            "results": results,
            "statistics": {
                "total": len(results),
                "valid": valid_count,
                "invalid": invalid_count,
                "risky": risky_count
            }
        }
        
    except Exception as e:
        logger.error(f"Validation error: {str(e)}")
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": str(e)}
        )

# ===================== SMTP TEST =====================
@app.post("/api/test-smtp")
async def test_smtp(
    host: str = Form(...),
    port: int = Form(587),
    username: str = Form(""),
    password: str = Form(""),
    use_tls: bool = Form(True),
    use_ssl: bool = Form(False)
):
    """Test SMTP connection with provided credentials"""
    try:
        logger.info(f"Testing SMTP: {host}:{port}, TLS: {use_tls}, SSL: {use_ssl}")
        
        # Connect to SMTP server
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=10)
        else:
            server = smtplib.SMTP(host, port, timeout=10)
            if use_tls:
                server.starttls()
        
        # Login if credentials provided
        if username and password:
            server.login(username, password)
        
        server.quit()
        
        return {"success": True, "message": "SMTP connection successful"}
        
    except Exception as e:
        logger.error(f"SMTP test failed: {str(e)}")
        return JSONResponse(
            status_code=400,
            content={"success": False, "error": str(e)}
        )

# ===================== SEND EMAILS =====================
@app.post("/api/send")
async def send_emails(request: dict):
    """Send emails to recipients"""
    try:
        # Extract request data
        recipients = request.get("recipients", [])
        smtp_config = request.get("smtp_config", {})
        subject = request.get("subject", "No Subject")
        body = request.get("body", "")
        use_html = request.get("use_html", True)
        dry_run = request.get("dry_run", False)
        attachments = request.get("attachments", [])
        rate = request.get("rate", 0.5)
        
        logger.info(f"Send request: {len(recipients)} recipients, dry_run: {dry_run}")
        
        # If dry run, return success immediately
        if dry_run:
            return {
                "success": True,
                "summary": {
                    "total": len(recipients),
                    "sent": len(recipients),
                    "failed": 0,
                    "dry_run": True
                },
                "message": "Dry run completed successfully"
            }
        
        # Validate SMTP config
        if not smtp_config.get('smtp_host'):
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": "SMTP host is required"}
            )
        
        # Send emails
        sent = 0
        failed = 0
        failed_emails = []
        
        for i, recipient in enumerate(recipients):
            try:
                logger.info(f"Sending email {i+1}/{len(recipients)} to {recipient}")
                
                # Create message
                msg = MIMEMultipart()
                msg['From'] = smtp_config.get('from_addr') or smtp_config.get('smtp_user') or 'sender@example.com'
                msg['To'] = recipient
                msg['Subject'] = subject
                
                # Attach body
                if use_html:
                    msg.attach(MIMEText(body, 'html'))
                else:
                    msg.attach(MIMEText(body, 'plain'))
                
                # Attach files if any
                for att in attachments:
                    try:
                        part = MIMEBase('application', 'octet-stream')
                        part.set_payload(base64.b64decode(att.get('content', '')))
                        encoders.encode_base64(part)
                        part.add_header(
                            'Content-Disposition',
                            f'attachment; filename="{att.get("filename", "file")}"'
                        )
                        msg.attach(part)
                    except Exception as att_err:
                        logger.error(f"Attachment error: {str(att_err)}")
                
                # Connect to SMTP
                if smtp_config.get('use_ssl'):
                    server = smtplib.SMTP_SSL(
                        smtp_config.get('smtp_host'),
                        smtp_config.get('smtp_port', 465),
                        timeout=30
                    )
                else:
                    server = smtplib.SMTP(
                        smtp_config.get('smtp_host'),
                        smtp_config.get('smtp_port', 587),
                        timeout=30
                    )
                    if smtp_config.get('use_tls'):
                        server.starttls()
                
                # Login if credentials provided
                if smtp_config.get('smtp_user') and smtp_config.get('smtp_pass'):
                    server.login(smtp_config['smtp_user'], smtp_config['smtp_pass'])
                
                # Send email
                server.send_message(msg)
                server.quit()
                
                sent += 1
                logger.info(f"Successfully sent to {recipient}")
                
                # Rate limiting
                if i < len(recipients) - 1:
                    await asyncio.sleep(rate)
                    
            except Exception as e:
                failed += 1
                failed_emails.append(recipient)
                logger.error(f"Failed to send to {recipient}: {str(e)}")
        
        return {
            "success": True,
            "summary": {
                "total": len(recipients),
                "sent": sent,
                "failed": failed,
                "failed_emails": failed_emails
            },
            "message": f"Sent {sent} emails, failed {failed}"
        }
        
    except Exception as e:
        logger.error(f"Send error: {str(e)}")
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": str(e)}
        )

# ===================== RUN SERVER =====================
if __name__ == "__main__":
    import uvicorn
    print("=" * 60)
    print("📧 EMAIL MARKETING BACKEND SERVER")
    print("=" * 60)
    print("✅ Server starting...")
    print("📍 URL: http://localhost:8000")
    print("📍 API Docs: http://localhost:8000/docs")
    print("📍 Health Check: http://localhost:8000/api/health")
    print("=" * 60)
    print("⚡ Press Ctrl+C to stop")
    print("=" * 60)
    uvicorn.run(app, host="0.0.0.0", port=8000)
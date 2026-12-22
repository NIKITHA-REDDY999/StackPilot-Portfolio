# Local session security

The normal Windows launcher uses an automatic local session. The existing manual routes remain available for explicit headless development and for historical regression tests. They reject setup and login during a normal launcher run.

## Trust boundary

The Windows account that can launch StackPilot and read its application data is the local trust boundary. The browser can reach the local API through the Next.js proxy. The frontend and FastAPI bind to loopback. Code already running with the same Windows user permissions has equivalent access to the launcher and its data directory.

HTTP cookies are scoped by hostname and path across ports. StackPilot opens managed apps with the alternate loopback hostname to keep the dashboard cookie off those requests. Manual navigation to a managed app using the dashboard hostname loses that separation. Running hostile content under the dashboard hostname on another local port remains a security limitation.

## Bootstrap and session lifecycle

The launcher prepares a cryptographically random, one-use credential after both health checks pass. It creates a digest manifest and a temporary HTML file in the application data directory for at most 90 seconds during ordinary operation. The browser submits the credential in a POST body and does not put it into the URL or command line. Next.js verifies the loopback Host. FastAPI verifies the Host and accepts the local file's `null` Origin only on the bootstrap POST. The endpoint compares the digest and consumes the manifest under a lock before creating a session. The 303 response redirects to the dashboard and prevents caching. A crash can leave an expired file on disk. Its grant is tied to the old launcher generation and cannot authorize a later run.

The session cookie uses Secure, HttpOnly and SameSite=Lax. Chromium accepted the cookie on the `localhost` dashboard and sent it after refresh. Existing authorization and CSRF checks protect project and Docker mutations. Foreign origins and unexpected Host names fail before mutation. Revision `0005` binds new automatic sessions to the launcher generation. A subsequent run rejects the preceding generation's cookies. Closing the browser or expiring the session requires stopping and starting the launcher to request a new grant.

## Account ownership

A sole existing account supplies the existing project ownership identity. When the database contains several accounts, the launcher console requires an explicit selection by account number. A fresh installation initializes a local owner with an unusable random password. The bootstrap endpoint selects the owner from the launcher manifest. It accepts no owner selection from the browser.

## Required verification

Five consecutive disposable Chromium cycles verified cookie flags, refresh, use after restart, replay rejection, incorrect Host and Origin, CSRF, detached login/setup paths, credential checks in application logs and credential-free navigation URLs. The default-browser scenario observed the bootstrap 303 and authenticated dashboard request after the Windows launcher opened the browser. The test report distinguishes browser navigation checks from a full persistent browser profile audit. Default browser log (private test evidence).

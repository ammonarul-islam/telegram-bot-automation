# Telegram বট অটোমেশন ওয়েবসাইট

এই ওয়েবসাইট দিয়ে একটা Telegram অ্যাকাউন্ট একবার লগইন করে, Excel ফাইল আপলোড করে, নিজের সাজানো ধাপ অনুযায়ী একটা নির্দিষ্ট Telegram বটে মেসেজ পাঠানো যায়।

- **বাটনে ক্লিক করতে হয় না।** তুমি বাটনের নাম set করে দেবে, ওয়েবসাইট ওই নামটাই বটে paste করে পাঠিয়ে দেবে, তাতেই automatic কাজ হয়ে যাবে।
- ধাপ তুমি নিজে সাজাবে: বাটনের নাম, আবার বাটনের নাম, তারপর চাইলে Excel-এর A কলামের details, তারপর B, C, D — যেখানে Excel থেকে information লাগবে না, সেখানে ওই ধাপ যোগই করবে না।
- এক সারির কাজ শেষ হলে পরের সারির জন্য একই ক্রম আবার চলবে।
- প্রথমবার একটা Telegram অ্যাকাউন্ট লগইন করলেই হবে, session backend-এ সেভ থাকবে — পরে আর লগইন লাগবে না। লগআউট করে অ্যাকাউন্ট বদলানোও যাবে।
- বটের রিপ্লাই তারিখ-সময়সহ ধরা হবে, রেজাল্ট TXT/CSV ডাউনলোড করা যাবে — প্রতিটা এন্ট্রির পাশে তারিখ থাকবে।

## ফোল্ডার

```
frontend/index.html        ওয়েবসাইটের পেজ (একটাই ফাইল)
backend/task.py             backend (FastAPI + Telethon)
backend/requirements.txt   Python প্যাকেজের তালিকা
backend/run.sh             backend চালানোর স্ক্রিপ্ট
deploy/termux-install.sh   Termux-এ প্রথমবার সেটআপ
deploy/nginx.conf.example  nginx reverse proxy-র উদাহরণ
.env.example               সেটিংসের নমুনা (কপি করে .env বানাতে হবে)
data/                      লগইন session, সেটিংস, আপলোড, রেজাল্ট (GitHub-এ যাবে না)
```

Backend-ই frontend পেজটা `/` ঠিকানায় দেখায়, আর API থাকে `/api/`-এর নিচে। আলাদা করে frontend চালাতে হয় না।

## Termux-এ চালানো (ফোনে)

Termux অ্যাপ খুলে একটার পর একটা চালাও:

```bash
pkg update -y
pkg install -y python git
git clone <তোমার-repo-র-লিংক>
cd telegram-bot-automation
bash deploy/termux-install.sh
```

তারপর ওয়েবসাইটের পাসওয়ার্ড বসাও:

```bash
nano .env
```

`ADMIN_PASSWORD=change-me-strong-password` লাইনটা বদলে নিজের শক্ত পাসওয়ার্ড লেখো, সেভ করে বের হও (Ctrl+O, Enter, Ctrl+X)।

Backend চালাও:

```bash
bash backend/run.sh
```

অথবা সরাসরি:

```bash
python3 -m uvicorn task:app --app-dir backend --host 0.0.0.0 --port 8000
```

তারপর ফোনের ব্রাউজারে খোলো: `http://127.0.0.1:8000`

একই Wi-Fi-এর অন্য ডিভাইস থেকে খুলতে চাইলে ফোনের IP ঠিকানা ব্যবহার করো, যেমন `http://192.168.1.10:8000`। Termux বন্ধ করলে বা ফোন ঘুমিয়ে গেলে backend থেমে যেতে পারে — কাজ চলার সময় Termux খোলা রাখো, দরকার হলে `termux-wake-lock` চালাও।

## কম্পিউটার / সার্ভারে চালানো

```bash
git clone <তোমার-repo-র-লিংক>
cd telegram-bot-automation
python3 -m pip install -r backend/requirements.txt
cp .env.example .env
nano .env          # ADMIN_PASSWORD বদলাও
bash backend/run.sh
```

ব্রাউজারে খোলো: `http://127.0.0.1:8000`

## nginx দিয়ে চালানো (domain থাকলে)

Backend আগে চালু রাখো। বাইরে থেকে backend সরাসরি খোলা রাখতে না চাইলে `.env`-তে `HOST=127.0.0.1` দাও, যাতে শুধু nginx-ই ওটাতে ঢুকতে পারে।

```bash
sudo cp deploy/nginx.conf.example /etc/nginx/sites-available/telegram-bot-automation
sudo nano /etc/nginx/sites-available/telegram-bot-automation   # server_name-এ নিজের domain বসাও
sudo ln -s /etc/nginx/sites-available/telegram-bot-automation /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
```

HTTPS-এর জন্য certbot দিয়ে সার্টিফিকেট নেওয়া ভালো:

```bash
sudo certbot --nginx -d your-domain.example
```

## ওয়েবসাইট ব্যবহার

1. **ওয়েবসাইটের পাসওয়ার্ড** দাও (`.env`-তে যেটা বসিয়েছ)। `ADMIN_PASSWORD` set না থাকলে ওয়েবসাইট পাসওয়ার্ড ছাড়াই খুলবে আর সতর্কবার্তা দেখাবে — বাইরে থেকে access থাকলে অবশ্যই set করো।
2. **Telegram লগইন:** API ID, API hash আর দেশের কোডসহ ফোন নম্বর দিয়ে “OTP পাঠাও” চাপো। Telegram অ্যাপে আসা OTP কোড বসাও, 2FA থাকলে 2FA পাসওয়ার্ডও বসাও, তারপর “লগইন করো”। একবার লগইন হলেই session সেভ থাকবে।
   - API ID আর API hash পাওয়া যায় https://my.telegram.org থেকে (API development tools)।
   - **API hash, OTP বা 2FA পাসওয়ার্ড কারো সঙ্গে বা চ্যাটে শেয়ার করো না** — শুধু এই ওয়েবসাইটের পেজেই দাও।
3. **বটের username** বসাও, যেমন `@botname`।
4. **Excel (.xlsx) বা CSV ফাইল** আপলোড করো। প্রথম সারি কলামের নাম (header) হলে ওই অপশনটা চালু রাখো।
5. **ধাপ সাজাও:** “বাটনের নামের ধাপ” আর “Excel information-এর ধাপ” যোগ করে ক্রম ঠিক করো। Excel ধাপে কোন কলাম (A, B, C, D…) থেকে details নেবে বেছে দাও, `{value}` মানে ওই কলামের মান। প্রতিটা ধাপের পরে কত সেকেন্ড অপেক্ষা করবে তাও set করা যাবে, যাতে বট রিপ্লাই দেওয়ার সময় পায়।
   - ধাপ ব্রাউজারেই auto-save হয়, সেটিংস JSON ডাউনলোড করে আবার ফিরিয়ে আনাও যায়, backend-এ সেভও করা যায়।
   - “প্রথম দুই সারি দিয়ে পরীক্ষা করো” চেপে ক্রমটা আগে দেখে নাও।
6. **“কাজ শুরু করো”** চাপো। লগে দেখা যাবে কোন সারির কোন ধাপ পাঠানো হলো আর বট কী রিপ্লাই দিল। মাঝপথে থামাতে **Stop** চাপো।
7. শেষে **রেজাল্ট TXT/CSV ডাউনলোড** করো — প্রতিটা এন্ট্রির পাশে তারিখ থাকবে।

## নিরাপত্তা

- API hash, Telegram session, আপলোড করা ফাইল আর রেজাল্ট থাকে `data/` ফোল্ডারে, আর `.env`-তে থাকে ওয়েবসাইটের পাসওয়ার্ড। দুটোই `.gitignore`-এ আছে — **কখনো GitHub-এ তুলবে না**।
- কোনো API response-এ API hash পুরোটা ফেরত দেওয়া হয় না, শুধু set আছে কিনা জানা যায়।
- লগইন করা Telegram অ্যাকাউন্টটা এই ওয়েবসাইট দিয়েই চালানো যায়, তাই ওয়েবসাইটের পাসওয়ার্ড শক্ত রাখো আর অচেনা কাউকে access দিও না।
- খুব দ্রুত অনেক মেসেজ পাঠালে Telegram সাময়িকভাবে অপেক্ষা করতে বলতে পারে (FloodWait) — ওয়েবসাইট তখন নিজে অপেক্ষা করে আবার চেষ্টা করবে। ধাপের অপেক্ষা বাড়িয়ে রাখলে ঝুঁকি কমে।

## সমস্যা হলে

- **পেজ খুলছে না:** backend চলছে কিনা দেখো (`bash backend/run.sh` চালু আছে তো?), ঠিকানা `http://127.0.0.1:8000` ঠিক আছে কিনা দেখো।
- **OTP আসছে না:** ফোন নম্বর দেশের কোডসহ ঠিক লিখেছ কিনা দেখো। OTP সাধারণত Telegram অ্যাপের ভেতরে আসে, SMS-এ নয়।
- **আবার লগইন চাইছে:** Telegram অ্যাপের Settings → Devices থেকে session বন্ধ করে দিলে, পাসওয়ার্ড বদলালে, বা `data/` ফোল্ডার মুছে গেলে আবার লগইন লাগবে।
- **Excel ফাইল উঠছে না:** শুধু `.xlsx` আর `.csv` চলবে। পুরোনো `.xls` হলে Excel থেকে `.xlsx` করে নাও।
- **বট রিপ্লাই দিচ্ছে না:** বটের username ঠিক আছে কিনা, বাটনের নাম হুবহু মিলছে কিনা, আর ধাপের অপেক্ষা যথেষ্ট কিনা দেখো। আগে Telegram অ্যাপে নিজে একবার একই ক্রমে পাঠিয়ে পরীক্ষা করে নাও।

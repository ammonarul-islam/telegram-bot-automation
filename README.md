# Telegram বট অটোমেশন ওয়েবসাইট

এই ওয়েবসাইট দিয়ে একটা Telegram অ্যাকাউন্ট একবার লগইন করে, Excel ফাইল আপলোড করে, একটা নির্দিষ্ট Telegram বটে fixed ক্রমে মেসেজ পাঠানো যায়।

- **বাটনে ক্লিক করতে হয় না।** তুমি তিনটা বাটনের নাম লিখে দেবে, ওয়েবসাইট ওই নামটাই বটে paste করে পাঠিয়ে দেবে, তাতেই automatic কাজ হয়ে যাবে।
- ক্রমটা fixed: **১ নম্বর বাটন → ২ নম্বর বাটন → ৩ নম্বর বাটন → শুধু A কলাম**। B, C, D... কলাম বটে পাঠানো হবে না।
- A কলাম পাঠানোর পর বট **“✍️ Now enter the acc password:”** পাঠালে ওই সারি সফল — পুরো সারির সব details (A, B, C, D, E, যত কলামই থাকুক) save হয়ে থাকবে, তারপর ওয়েবসাইট বটে **❌ Cancel** পাঠিয়ে পরের সারিতে যাবে। আগের **“✍️ Enter the Twit(X) acc login…”** text-টা সফল নয়, ওটা বট login চাইছে। আর A পাঠানোর পর **“❌ This login is already used. Please choose another.”** আসলে ওই সারি বাতিল/invalid — save হবে না, তবে **❌ Cancel** একবার পাঠিয়ে পরের সারি শুরু হবে।
- **Download successful rows Excel** button-এ শুধু সফল সারিগুলোই সব কলামসহ download হবে; অসফল সারি থাকবে না।
- এক সারির কাজ শেষ হলে আবার ১ নম্বর বাটন থেকে পরের সারির জন্য একই ক্রম চলতেই থাকবে, সব সারি শেষ না হওয়া পর্যন্ত।
- **প্রতি ওয়েবসাইটে ID select করা যাবে:** দুই ওয়েবসাইটেই **⇄ Switch** panel-এ প্রতি ID-র পাশের **Work** tick দিয়ে বেছে নেওয়া যাবে কোন কোন ID দিয়ে কাজ হবে — ১টা, ২টা, ৩টা, ৪টা, ৫টা বা login করা সবগুলো, যেকোনো সংখ্যা; কোনো fixed সংখ্যা নেই। A-কলাম ওয়েবসাইটে প্রথমে সব ID tick করা থাকে, Details ওয়েবসাইটে প্রথমে শুধু active ID tick থাকে; বদলালে সেই selection-ই save হয়ে থাকবে (refresh/restart/cleanup-এর পরেও)। শুধু tick করা ID-গুলোই rotation-এ একসঙ্গে আলাদা আলাদা সারি নিয়ে কাজ করবে, tick না করা ID কিছু পাঠাবে না। একটাও tick না থাকলে Start হবে না। বট কোনো account-কে wait করতে বললে (যেমন ১৮ সেকেন্ড) ওই account countdown নিয়ে থামবে, বাকি accountগুলো কাজ চালিয়ে যাবে; wait শেষ হলে ওই account ঠিক যেখানে থেমেছিল সেখান থেকেই আবার শুরু করবে। মাত্র ১টা account login থাকলে ওইটা দিয়েই চলবে, Live panel-এ note দেখাবে। Live panel-এ প্রতিটা account-এর চলতি সারি, ধাপ আর wait countdown দেখা যাবে।
- **Smart recovery:** বট সবসময় একই text দেয় না। সিরিয়ালের বাইরে অচেনা/abnormal reply এলে (বা A পাঠানোর পর কোনো reply-ই না এলে) ওয়েবসাইট নিজে সিদ্ধান্ত নিয়ে বটে **/start** পাঠিয়ে ওই সারি আবার ১ নম্বর বাটন থেকে নতুন করে শুরু করবে — এক সারিতে সর্বোচ্চ ২ বার। তাতেও ঠিক না হলে ওই সারি বাদ যাবে (save হবে না), log-এ কারণ লেখা থাকবে, পরের সারি চলবে।
- **আলাদা Details Submit ওয়েবসাইট:** https://ammonarul-islam.github.io/telegram-bot-automation/details/ — আগের মতো **১ নম্বর বাটন → ২ নম্বর বাটন → ৩ নম্বর বাটন → A → B → C → D** কলামের details একে একে submit হবে, প্রতি সারিতে একই ক্রম। এখানেও tick দিয়ে যেকোনো সংখ্যার ID select করা যাবে (প্রথমে শুধু active ID tick থাকে)। Login আবার করতে হবে না, একই login দুই ওয়েবসাইটেই চলবে। তবে Excel file, button-এর নাম, ID selection, pause/resume, log আর approved list দুই ওয়েবসাইটের আলাদা — একটায় upload/run/refresh-cleanup করলে অন্যটার কিছু মুছবে না। **দুই ওয়েবসাইট একসঙ্গে চলতে পারবে শুধু আলাদা ID দিয়ে** — একই ID দুই জায়গায় tick থাকলে, একটা চললে বা pause থাকলে অন্যটা Start হবে না, কোন ID-তে সমস্যা তা লেখা উঠবে। Details ওয়েবসাইটে Cancel/successful-rows/smart-recovery নেই; bot wait বললে pause করে একই ধাপ আবার পাঠাবে, “login already used” এলে ওই সারি বাদ দিয়ে পরের সারি শুরু হবে। সব সারি শেষ হলে Details ওয়েবসাইট late approval-এর জন্য অপেক্ষা করতেই থাকবে (কোনো fixed সময় নেই) — কতক্ষণ ধরে অপেক্ষা চলছে তা count হয়ে দেখা যাবে, approved username-গুলো (শুধু username, পাশে কিছু নয়) live log-এর নিচে একে একে উঠবে। File-এর **শেষ username**-এর approval এলেই বোঝা যাবে সব approval এসে গেছে, তখন অপেক্ষা নিজে থেকে শেষ হবে; শেষ username কখনো approve না হলে **End wait** চেপে নিজে শেষ করতে হবে। অপেক্ষার সময় page refresh করলে কিছু মুছবে না; অপেক্ষা শেষ হলে approved Excel download করে তারপর refresh করলে তবেই কাজের data মুছবে। **Rejected list (Details ওয়েবসাইট):** bot “login already used” বলা সারি আর approval না পাওয়া সারি — দুই ধরনই rejected। Already-used সারি run চলার সময়ই rejected list-এ উঠবে (শুধু A কলামের username, পাশে কিছু নয়, count-সহ); approval না পাওয়া সারিগুলো অপেক্ষা শেষ হলেই final list-এ যোগ হবে (End wait চাপলে তখন পর্যন্ত আসা approval দিয়েই final হবে)। **Download rejected Excel** বোতামে rejected username-গুলোর (শুধু A কলাম) Excel download হবে, বোতামে count দেখা যাবে। Refresh-cleanup-এ rejected list-ও মুছে যাবে, তাই অপেক্ষা শেষের পর refresh-এর আগে download করে নিতে হবে।
- ওয়েবসাইটে **লাইভ** দেখা যাবে: চলতি সারি, চলতি ধাপ, সবশেষে কী পাঠানো হলো, বটের রিপ্লাই আর progress।
- প্রথমবার একটা Telegram অ্যাকাউন্ট লগইন করলেই হবে, session backend-এ সেভ থাকবে — পরে আর লগইন লাগবে না। লগআউট করে অ্যাকাউন্ট বদলানোও যাবে।
6. কাজ শেষে **Download successful rows Excel** চেপে সফল সারিগুলো (সব কলামসহ) আর **Download Excel** চেপে approved username-গুলো download করো। তারপর পেজ refresh করলেই কাজের সব data (Excel file-সহ) মুছে যাবে — পরের কাজের জন্য Excel আবার upload করতে হবে। Login আর button-এর নাম থেকে যাবে।

## ফোল্ডার

```
frontend/index.html        A-কলাম ওয়েবসাইটের পেজ (একটাই ফাইল)
details/index.html         আলাদা Details Submit ওয়েবসাইটের পেজ (A, B, C, D)
backend/task.py             backend (Python stdlib + Telethon)
backend/requirements.txt   Python প্যাকেজের তালিকা
backend/run.sh             backend চালানোর স্ক্রিপ্ট
deploy/termux-install.sh   Termux-এ প্রথমবার সেটআপ
deploy/nginx.conf.example  nginx reverse proxy-র উদাহরণ
.env.example               সেটিংসের নমুনা (কপি করে .env বানাতে হবে)
data/                      লগইন session, সেটিংস, আপলোড, রেজাল্ট (GitHub-এ যাবে না)
```

Backend-ই frontend পেজটা `/` ঠিকানায় দেখায়, আর API থাকে `/api/`-এর নিচে। আলাদা করে frontend চালাতে হয় না।

## দুইটা লিংক

1. **GitHub Pages লিংক (মূল):** https://ammonarul-islam.github.io/telegram-bot-automation/
   - HTML পেজটা আসে সরাসরি GitHub থেকে, তাই সবসময় সবচেয়ে নতুনটা পাবে — HTML বদলালে Termux-এ আর update করতে হবে না, শুধু পেজ refresh করলেই হবে।
   - কিন্তু backend তোমার Termux-এই চলবে, তাই পেজ খোলার আগে Termux-এ backend চালু রাখতে হবে (নিচের command)। Backend বন্ধ থাকলে পেজে লেখা উঠবে Termux-এ backend চালু করতে।
2. **Local লিংক (fallback):** http://127.0.0.1:8000
   - HTML আর backend দুটোই Termux থেকে আসে। GitHub Pages কোনো কারণে না খুললে এইটা ব্যবহার করো।

**GitHub Pages একবার চালু করা (শুধু প্রথমবার):** GitHub-এ repository খুলে **Settings → Pages → Build and deployment → Source: Deploy from a branch → Branch: `main` → Folder: `/ (root)` → Save**। একটু পরেই উপরের Pages লিংকটা চালু হয়ে যাবে।

## Termux-এ চালানো (ফোনে)

Termux খুলে শুধু এই একটা command paste করে Enter দাও:

```bash
cd ~/telegram-bot-automation && python3 backend/task.py
```

তারপর এই লিংকে ক্লিক করলেই ওয়েবসাইটে ঢুকতে পারবে: http://127.0.0.1:8000

**Auto-update:** ওয়েবসাইটের HTML/পেজ বদলালে আর Termux-এ `git pull` করতে হবে না। পেজ খোলার সময় (কাজ না চললে) backend নিজেই GitHub থেকে নতুন পেজ টেনে নেয় — শুধু পেজটা refresh করলেই নতুনটা আসবে। চালু হওয়ার সময়ও একবার নিজে update টেনে নেয়। backend-এর code (`backend/task.py`) বদলালেও Termux-এ কিছু করতে হবে না — কাজ না চললে backend নিজেই restart হয়ে নতুন code নিয়ে নেবে (login session আর Stop/Resume-এর জায়গা সেভ থাকে)। কাজ চলার সময় update থামবে না, কাজ শেষ হলেই হবে। Auto-update বন্ধ করতে চাইলে `.env`-তে `AUTO_UPDATE=0` দাও।

কোনো `.env` বদলাতে হবে না, কোনো পাসওয়ার্ড নেই — ওয়েবসাইট খুললেই সরাসরি Telegram login-এর পেজ আসবে। Backend শুধু Python-এর নিজের library, Telethon আর openpyxl ব্যবহার করে।

**Multiple accounts:** profile card-এর উপরে ডানদিকে **⇄ Switch** button — ওখান থেকে ৩-৪টা (সর্বোচ্চ ১০টা) Telegram account login করে switch করা যাবে। প্রতিটা account-এর session backend-এর `data/` folder-এই থাকে, GitHub-এ যায় না। কাজ চলার সময় switch করা যাবে না — আগে Stop করতে হবে।

**কাজ শেষে refresh করলেই সব মুছে যাবে:** কাজ (run) শেষ হলে Excel file, সফল সারি, approved username আর live log — সবকিছুই দেখা/download করা যাবে, কিছুই মুছবে না। তারপর পেজটা **refresh** করলেই কাজের সব data auto delete হয়ে যাবে। শুধু Telegram login (সব account), তোমার লেখা button-এর নাম/bot username/wait আর ID selection থেকে যাবে। কাজ চলার সময় বা Stop দিয়ে মাঝপথে থামিয়ে refresh করলে কিছুই মুছবে না — Resume ঠিক জায়গা থেকেই চলবে। সফল সারি আর approved username server-এ save থাকে না, শুধু memory-তে থাকে download/refresh পর্যন্ত — download না করে refresh/backend restart করলে হারিয়ে যাবে।

প্রথমবার project-টা ফোনে না থাকলে একবার clone করে নাও:

```bash
cd ~ && git clone <তোমার-repo-র-লিংক> && cd telegram-bot-automation && python3 backend/task.py
```

Telethon বা openpyxl install না থাকলে শুধু তখনই এইটা চালাও:

```bash
pip install -r backend/requirements.txt
```

একই Wi-Fi-এর অন্য ডিভাইস থেকে খুলতে চাইলে ফোনের IP ঠিকানা ব্যবহার করো, যেমন `http://192.168.1.10:8000`। Termux বন্ধ করলে বা ফোন ঘুমিয়ে গেলে backend থেমে যেতে পারে — কাজ চলার সময় Termux খোলা রাখো, দরকার হলে `termux-wake-lock` চালাও।

## কম্পিউটার / সার্ভারে চালানো

```bash
git clone <তোমার-repo-র-লিংক>
cd telegram-bot-automation
python3 -m pip install -r backend/requirements.txt
cp .env.example .env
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

1. **Telegram লগইন:** API ID, API hash আর দেশের কোডসহ ফোন নম্বর দিয়ে “OTP পাঠাও” চাপো। Telegram অ্যাপে আসা OTP কোড বসাও, 2FA থাকলে 2FA পাসওয়ার্ডও বসাও, তারপর “লগইন করো”। একবার লগইন হলেই session সেভ থাকবে।
   - API ID আর API hash পাওয়া যায় https://my.telegram.org থেকে (API development tools)।
   - **API hash, OTP বা 2FA পাসওয়ার্ড কারো সঙ্গে বা চ্যাটে শেয়ার করো না** — শুধু এই ওয়েবসাইটের পেজেই দাও।
2. **বটের username** বসাও, যেমন `@botname`।
3. **Excel (.xlsx) বা CSV ফাইল** আপলোড করো। প্রথম সারি কলামের নাম (header) হলে ওই অপশনটা চালু রাখো।
4. **তিনটা বাটনের নাম লেখো:** ১ নম্বর, ২ নম্বর আর ৩ নম্বর বাটনের নাম হুবহু লেখো। তারপর Excel-এর শুধু A কলাম যাবে — আলাদা করে ধাপ সাজাতে হবে না। প্রতিটা মেসেজের পরে কত সেকেন্ড অপেক্ষা করবে তা set করা যাবে, যাতে বট রিপ্লাই দেওয়ার সময় পায়।
   - বাটনের নাম ব্রাউজারেই auto-save হয়, কাজ শুরু করলে backend-এও সেভ হয়ে যায়।
5. **“কাজ শুরু করো”** চাপো। নিচের **লাইভ** অংশে দেখা যাবে চলতি সারি (যেমন ২/১০), চলতি ধাপ (যেমন ২ নম্বর বাটন বা A কলাম), সবশেষে কী পাঠানো হলো, বট কী রিপ্লাই দিল আর কতটা কাজ এগোলো। মাঝপথে থামাতে **Stop** চাপো।
6. কাজ শেষে **Download successful rows Excel** চেপে সফল সারিগুলো (সব কলামসহ) আর **Download Excel** চেপে approved username-গুলো download করো। তারপর পেজ refresh করলেই কাজের সব data (Excel file-সহ) মুছে যাবে — পরের কাজের জন্য Excel আবার upload করতে হবে। Login আর button-এর নাম থেকে যাবে।

## নিরাপত্তা

- API hash, Telegram session আর আপলোড করা ফাইল থাকে `data/` ফোল্ডারে (কাজ শেষে refresh করলে ফাইল মুছে যায়)। এটা `.gitignore`-এ আছে — **কখনো GitHub-এ তুলবে না**।
- কোনো API response-এ API hash পুরোটা ফেরত দেওয়া হয় না, শুধু set আছে কিনা জানা যায়।
- এই ওয়েবসাইটে কোনো পাসওয়ার্ড নেই — যে এই ঠিকানায় ঢুকতে পারবে, সে লগইন করা Telegram অ্যাকাউন্টটা চালাতে পারবে। তাই ওয়েবসাইটটা নিজের ফোন/নিজের নেটওয়ার্কেই রাখো, অচেনা কাউকে access দিও না, আর public internet-এ খোলা রেখো না।
- খুব দ্রুত অনেক মেসেজ পাঠালে Telegram সাময়িকভাবে অপেক্ষা করতে বলতে পারে (FloodWait) — ওয়েবসাইট তখন নিজে অপেক্ষা করে আবার চেষ্টা করবে। ধাপের অপেক্ষা বাড়িয়ে রাখলে ঝুঁকি কমে।
- বট নিজে যদি বলে “You are making requests too often. Please wait 12 sec.” — ওয়েবসাইট তখন ওই সময়টুকু (১ সেকেন্ড, ৩ সেকেন্ড, ১২ সেকেন্ড, যতই হোক) পুরোপুরি বন্ধ থাকবে, কিছুই পাঠাবে না। লাইভ অংশে countdown দেখাবে কত সেকেন্ড বাকি। সময় শেষ হলে যেই ধাপের মেসেজটা বট নেয়নি, ঠিক সেখান থেকেই আবার শুরু হবে — ওই মেসেজটা আবার পাঠিয়ে তারপর ক্রম চলতে থাকবে।

## সমস্যা হলে

- **পেজ খুলছে না:** backend চলছে কিনা দেখো (`bash backend/run.sh` চালু আছে তো?), ঠিকানা `http://127.0.0.1:8000` ঠিক আছে কিনা দেখো।
- **OTP আসছে না:** ফোন নম্বর দেশের কোডসহ ঠিক লিখেছ কিনা দেখো। OTP সাধারণত Telegram অ্যাপের ভেতরে আসে, SMS-এ নয়।
- **আবার লগইন চাইছে:** Telegram অ্যাপের Settings → Devices থেকে session বন্ধ করে দিলে, পাসওয়ার্ড বদলালে, বা `data/` ফোল্ডার মুছে গেলে আবার লগইন লাগবে।
- **Excel ফাইল উঠছে না:** শুধু `.xlsx` আর `.csv` চলবে। পুরোনো `.xls` হলে Excel থেকে `.xlsx` করে নাও।
- **বট রিপ্লাই দিচ্ছে না:** বটের username ঠিক আছে কিনা, বাটনের নাম হুবহু মিলছে কিনা, আর ধাপের অপেক্ষা যথেষ্ট কিনা দেখো। আগে Telegram অ্যাপে নিজে একবার একই ক্রমে পাঠিয়ে পরীক্ষা করে নাও।

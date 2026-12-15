#!/data/data/com.termux/files/usr/bin/bash
# Termux-এ প্রথমবার সেটআপ। repo clone করার পর repo-র ভেতর থেকে চালাও:
#   bash deploy/termux-install.sh
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

pkg update -y
pkg install -y python git

python3 -m pip install --upgrade pip
python3 -m pip install -r backend/requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  echo ""
  echo ".env ফাইল বানানো হয়েছে। এখন ওটা খুলে ADMIN_PASSWORD বদলে নিজের পাসওয়ার্ড বসাও:"
  echo "  nano .env"
fi

echo ""
echo "সেটআপ শেষ। Backend চালাতে:"
echo "  bash backend/run.sh"
echo "তারপর ফোনের ব্রাউজারে খোলো: http://127.0.0.1:8000"

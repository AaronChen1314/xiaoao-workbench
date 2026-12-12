import sys
import os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'email_web'))

from email_web.app import app

if __name__ == '__main__':
    app.run(host="127.0.0.1", port=49707, debug=False)

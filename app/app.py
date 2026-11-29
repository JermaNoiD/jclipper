# Entry point for gunicorn (`gunicorn app:app`) and `python app.py` for local development.
from jclipper import create_app

app = create_app()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True, use_reloader=False)

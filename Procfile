web: python manage.py collectstatic --noinput && python manage.py migrate --noinput && gunicorn trustbyte.wsgi:application --config gunicorn.conf.py

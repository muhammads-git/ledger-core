# have a base image
FROM python:3.13-slim

# set the workdirectory path
WORKDIR /app

# copy the requirements.txt into image directory first then RUN
COPY requirements.txt .
# execute the package installer command, before running the containor , so that the dockerfile can have the
# dependencies installed inside it...
RUN pip install --no-cache-dir -r requirements.txt

# copy the rest of the code to dockerfile directory
COPY . .

CMD ["uvicorn","api.main:app","--host","0.0.0.0","--port","8000"]



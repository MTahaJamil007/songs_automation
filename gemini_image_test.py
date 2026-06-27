import requests
from urllib.parse import quote

prompt = """
Ultra realistic cinematic YouTube thumbnail,
cyberpunk singer,
dramatic lighting,
8k,
masterpiece,
high contrast,
center composition,
no text,
16:9
"""

url = f"https://image.pollinations.ai/prompt/{quote(prompt)}"

response = requests.get(url)

with open("thumbnail.jpg", "wb") as f:
    f.write(response.content)

print("Saved!")
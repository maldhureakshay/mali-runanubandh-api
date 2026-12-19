import requests
import pandas as pd

def decode_secret_message(doc_url):
    # Step 1: Download the published Google Doc as HTML
    html = requests.get(doc_url).text

    # Step 2: Extract the table of (x, character, y) data
    table = pd.read_html(html)[0]
    table.columns = ["x", "char", "y"]

    # Step 3: Store each character at its (x, y) position
    grid = {}
    for index, row in table.iterrows():
        x = row["x"]
        y = row["y"]
        char = row["char"]
        grid[(x, y)] = char

    # Step 4: Find how wide and tall the grid needs to be
    max_x = table["x"].max()
    max_y = table["y"].max()

    # Step 5: Print the grid.
    # y=0 is the BOTTOM row, so we start from the top (max_y) and count down.
    for y in range(max_y, -1, -1):
        line = ""
        for x in range(max_x + 1):
            if (x, y) in grid:
                line = line + grid[(x, y)]
            else:
                line = line + " "  # blank space if no character here
        print(line)


decode_secret_message(
    "https://docs.google.com/document/d/e/2PACX-1vSvM5gDlNvt7npYHhp_XfsJvuntUhq184By5xO_pA4b_gCWeXb6dM6ZxwN8rE6S4ghUsCj2VKR21oEP/pub"
)
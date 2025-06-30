import requests
from bs4 import BeautifulSoup
import csv

class DoubanSpider:
    def __init__(self, url):
        self.url = url
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/58.0.3029.110 Safari/537.3'}

    def fetch_data(self):
        response = requests.get(self.url, headers=self.headers)
        if response.status_code == 200:
            return response.text
        else:
            return None

    def parse_data(self, html):
        soup = BeautifulSoup(html, 'html.parser')
        movie_items_list = soup.find_all('div', class_='info')
        return movie_items_list

    def save_to_csv(self, movie_items_list, filename='douban_movies.csv'):
        with open(filename, 'w', newline='', encoding='utf-8') as csvfile:
            writer = csv.writer(csvfile)
            writer.writerow(['Rank', 'Title', 'Year', 'Rating', 'Link'])
            for item in movie_items_list:
                rank = item.find('em').get_text()
                title = item.find('span', class_='title').get_text()
                year = item.find('span', class_='year').get_text()
                rating = item.find('span', class_='rating_num').get_text()
                link = 'https://movie.douban.com' + item.find('a')['href']
                writer.writerow([rank, title, year, rating, link])

    def crawl_movies(self):
        html = self.fetch_data()
        if html:
            movie_items_list = self.parse_data(html)
            self.save_to_csv(movie_items_list)

# 使用类来爬取数据
spider = DoubanSpider('https://movie.douban.com/top250')
spider.crawl_movies()
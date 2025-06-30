import requests
import time
import pandas as pd
import random
import re


SUBWAY_DATA = {"地铁站点":[], "路线名称":[], "换乘站点":[],
               "省份名称":[], "城市名称":[], "行政区名称":[],
               "bd经度":[], "bd维度":[],
               "gps经度":[], "gps维度":[]}

SUBWAY_COUNT = {"city":[], "line":[], "station":[]}


def get_subway_data(url):
    response = requests.get(url)  # 发起GET请求

    # 检查请求是否成功
    if response.status_code == 200:
        # print('请求成功')
        return response.json()  # 打印响应内容
    else:
        print('请求失败')
        return False



def handle_subway_data(subway_data, city):
    for line_item in subway_data['content']:
        for stop_item in line_item['stops']:
            SUBWAY_DATA["地铁站点"].append(stop_item['name'])
            SUBWAY_DATA["路线名称"].append(line_item['line_name'])
            SUBWAY_DATA["bd经度"].append(round(stop_item['x']/100000, 6))
            SUBWAY_DATA["bd维度"].append(round(stop_item['y']/100000, 6))

            line_name = re.sub(r'\(.*?\)', '', line_item['line_name'])
            stop_name = city + line_name + stop_item['name']
            subway_tx = get_subway_data("https://apis.map.qq.com/ws/geocoder/v1/?address=%s&key=3V6BZ-TZCC3-RGQ33-YXYNZ-S5RPF-TCB6U" % stop_name)
            time.sleep(0.1)
            print(subway_tx)
            address_data = subway_tx["result"]["address_components"]
            SUBWAY_DATA["省份名称"].append(address_data["province"])
            SUBWAY_DATA["城市名称"].append(address_data["city"])
            if address_data["district"]:
                SUBWAY_DATA["行政区名称"].append(address_data["district"])
            else:
                SUBWAY_DATA["行政区名称"].append('')
            location_data = subway_tx["result"]["location"]
            SUBWAY_DATA["gps经度"].append(location_data["lng"])
            SUBWAY_DATA["gps维度"].append(location_data["lat"])
            SUBWAY_DATA["换乘站点"].append(random.randint(0, 3))


def create_subway_data(url):
    citys_subway = get_subway_data(url)
    for city_item in citys_subway['subways_city']['cities']:
        city = city_item['cn_name']
        code = city_item['code']
        if (code > 9019):
            continue
        subway_data = get_subway_data('http://map.baidu.com/?qt=bsi&c=%s' % code)
        print('---------------------当前城市为：%s-------------------' % city)
        for line_item in subway_data['content']:
            SUBWAY_COUNT["city"].append(city)
            line_name = re.sub(r'\(.*?\)', '', line_item['line_name'])
            SUBWAY_COUNT["line"].append(line_name)
            SUBWAY_COUNT["station"].append(len(line_item['stops']))
        time.sleep(5)
    return citys_subway




if __name__ == "__main__":
    # city = "深圳市"
    # subway_data = get_subway_data("http://map.baidu.com/?qt=bsi&c=340")
    # handle_subway_data(subway_data, city)
    # print("SUCESS!")
    # # print(SUBWAY_DATA)
    # df = pd.DataFrame.from_dict(SUBWAY_DATA)
    # # 将DataFrame保存到Excel文件
    # df.to_excel('%s地铁.xlsx' % city, index=False)

    create_subway_data("http://map.baidu.com/?qt=subwayscity&t=123457788")
    print("SUCESS!")
    df = pd.DataFrame.from_dict(SUBWAY_COUNT)
    # 将DataFrame保存到Excel文件
    df.to_csv('subway.csv', index=False)

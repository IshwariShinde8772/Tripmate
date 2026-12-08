#from tools.tavily_tool import tavily_search
from tools.flight_tool import search_flights
#res = tavily_search("Best hotel in New York City")
#print(res)

res=search_flights("Plan a 7 days Japan trip from india")
print(res)